"""P8 智能战斗大脑：扫描线聚怪、三层护栏、落点预演与在线热力蹲点。

本模块只做确定性决策，不读文件、不等待、不注入键鼠。坐标单位由调用方决定，
但同一次调用必须一致；世界坐标接入由 demo_follow_me.py 负责。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Iterable, Optional, Sequence


@dataclass(frozen=True)
class WorldRect:
    x: float
    y: float
    w: float
    h: float

    @classmethod
    def from_dict(cls, raw) -> Optional["WorldRect"]:
        if not isinstance(raw, dict):
            return None
        try:
            x, y = float(raw["x"]), float(raw["y"])
            w, h = float(raw["w"]), float(raw["h"])
        except (KeyError, TypeError, ValueError):
            return None
        if not all(math.isfinite(v) for v in (x, y, w, h)) or w <= 0 or h <= 0:
            return None
        return cls(x, y, w, h)

    def contains(self, x: float, y: float) -> bool:
        return self.x <= float(x) <= self.x + self.w and self.y <= float(y) <= self.y + self.h


@dataclass(frozen=True)
class StandingPlan:
    x: float
    interval: tuple[float, float]
    coverage: int
    covered: tuple[int, ...]
    current_coverage: int


@dataclass(frozen=True)
class LandingPreview:
    ok: bool
    x: Optional[float]
    reason: str
    bounds: Optional[tuple[float, float]] = None


@dataclass(frozen=True)
class CombatDecision:
    action: str                 # attack / engage / return / camp / patrol / idle
    target_x: Optional[float]
    reason: str
    layer: str                  # external / cliff / fence / combat
    coverage: int = 0
    current_coverage: int = 0
    covered: tuple[int, ...] = ()


def _finite(value) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def legal_x_bounds(platform_bounds=None, fence: Optional[WorldRect] = None,
                   edge_margin: float = 0.0) -> Optional[tuple[float, float]]:
    """悬崖与围栏求交；平台边界必须已知， unknown 不用无限区间冒充安全。"""
    if platform_bounds is None:
        return None
    try:
        lo = float(platform_bounds[0]) + max(0.0, float(edge_margin))
        hi = float(platform_bounds[1]) - max(0.0, float(edge_margin))
    except (TypeError, ValueError, IndexError):
        return None
    if fence is not None:
        lo, hi = max(lo, fence.x), min(hi, fence.x + fence.w)
    if not all(math.isfinite(v) for v in (lo, hi)) or hi < lo:
        return None
    return (lo, hi)


def scanline_stand(monster_xs: Sequence[float], radius: float,
                   legal_bounds: Optional[tuple[float, float]] = None,
                   current_x: Optional[float] = None,
                   center_bias: float = 0.35) -> Optional[StandingPlan]:
    """一维扫描线求最大覆盖站位，再在最大覆盖平台内做怪物重心偏置。

    每只怪生成 [x-R,x+R]。端点排序一次，扫描本身 O(N)，总复杂度 O(N log N)。
    同一最大覆盖有多个区间时，优先离当前站位近的区间；目标不会贴区间边缘。
    """
    try:
        radius = float(radius)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(radius) or radius <= 0:
        return None
    valid_xs = [(idx, float(x)) for idx, x in enumerate(monster_xs) if _finite(x)]
    if not valid_xs:
        return None
    xs_by_idx = {idx: x for idx, x in valid_xs}
    bounds = None
    if legal_bounds is not None:
        try:
            lo, hi = float(legal_bounds[0]), float(legal_bounds[1])
        except (TypeError, ValueError, IndexError):
            return None
        if not all(math.isfinite(v) for v in (lo, hi)) or hi < lo:
            return None
        bounds = (min(lo, hi), max(lo, hi))
    intervals = []
    for index, x in valid_xs:
        lo, hi = x - radius, x + radius
        if bounds is not None:
            lo, hi = max(lo, bounds[0]), min(hi, bounds[1])
        if hi >= lo:
            intervals.append((lo, hi, index))
    if not intervals:
        return None

    # 精确闭区间扫描线：同坐标先处理进入(0)再处理离开(1)，不引入 hi+eps 越界漂移。
    eps = max(1e-7, radius * 1e-9)
    events = []
    for lo, hi, _index in intervals:
        events.append((lo, 0, 1))
        events.append((hi, 1, -1))
    events.sort(key=lambda item: (item[0], item[1]))
    active = 0
    best = -1
    segments: list[tuple[float, float]] = []

    def _record_seg(seg_lo: float, seg_hi: float, cov: int) -> None:
        nonlocal best, segments
        if cov <= 0:
            return
        if cov > best:
            best = cov
            segments = [(seg_lo, seg_hi)]
        elif cov == best:
            segments.append((seg_lo, seg_hi))

    i = 0
    n_ev = len(events)
    while i < n_ev:
        x = events[i][0]
        j = i
        while j < n_ev and events[j][0] == x and events[j][1] == 0:
            active += events[j][2]
            j += 1
        peak_at_x = active
        k = j
        while k < n_ev and events[k][0] == x:
            active += events[k][2]
            k += 1
        if peak_at_x > active:
            _record_seg(x, x, peak_at_x)
        if k < n_ev and active > 0:
            next_x = events[k][0]
            if next_x > x:
                _record_seg(x, next_x, active)
        i = k
    if best <= 0 or not segments:
        return None

    cur = float(current_x) if _finite(current_x) else None
    current_coverage = (sum(1 for _idx, x in valid_xs if abs(x - cur) <= radius + eps)
                        if cur is not None else 0)
    bias = min(1.0, max(0.0, float(center_bias)))
    def _segment_key(pair):
        lo, hi = pair
        mid = (lo + hi) / 2.0
        if cur is None:
            distance = 0.0
        elif lo <= cur <= hi:
            distance = 0.0
        else:
            distance = min(abs(cur - lo), abs(cur - hi))
        # 先选区间再做一次 O(N) 重心统计；不能对全部同分区间分别扫全部怪物。
        return (distance, abs(mid - cur) if cur is not None else 0.0,
                -(hi - lo), lo)

    lo, hi = min(segments, key=_segment_key)
    if bounds is not None:
        lo = min(max(lo, bounds[0]), bounds[1])
        hi = min(max(hi, bounds[0]), bounds[1])
        if hi < lo:
            lo = hi
    mid = (lo + hi) / 2.0
    covered = tuple(index for ilo, ihi, index in intervals
                    if ilo - eps <= mid <= ihi + eps)
    if not covered:
        return None
    centroid = sum(xs_by_idx[index] for index in covered) / len(covered)
    target = (1.0 - bias) * mid + bias * centroid
    # 向区间内部收一点，避免“最大覆盖”却把角色停在技能判定圈切线上。
    inner = min(radius * 0.08, max(0.0, hi - lo) * 0.25)
    target = min(max(target, lo + inner), hi - inner)
    if bounds is not None:
        target = min(max(target, bounds[0]), bounds[1])
    return StandingPlan(float(target), (float(lo), float(hi)),
                        int(best), tuple(sorted(covered)), int(current_coverage))


def preview_teleport_landing(current_x: float, target_x: float,
                             max_distance: float, platform_bounds,
                             fence: Optional[WorldRect] = None,
                             edge_margin: float = 25.0,
                             surface_validator: Optional[Callable[[float], bool]] = None
                             ) -> LandingPreview:
    """预演实际想要到达的点；越界直接否决，绝不把非法落点悄悄夹回平台。"""
    if not all(_finite(v) for v in (current_x, target_x, max_distance)) or max_distance <= 0:
        return LandingPreview(False, None, "invalid_parameters")
    bounds = legal_x_bounds(platform_bounds, fence, edge_margin)
    if bounds is None:
        return LandingPreview(False, None, "cliff_or_fence_no_landing")
    distance = float(target_x) - float(current_x)
    if abs(distance) < 1e-6:
        return LandingPreview(False, None, "already_arrived", bounds)
    step = min(abs(distance), float(max_distance))
    landing = float(current_x) + math.copysign(step, distance)
    if not bounds[0] <= landing <= bounds[1]:
        return LandingPreview(False, None, "cliff_or_fence_landing_denied", bounds)
    if surface_validator is not None and not surface_validator(landing):
        return LandingPreview(False, None, "surface_denied", bounds)
    return LandingPreview(True, landing, "ok", bounds)


class MonsterHeatmap:
    """按 track 更新的在线一维热力；旧样本指数衰减，峰值仍用扫描线求。"""

    def __init__(self, radius: float, half_life_s: float = 45.0,
                 ttl_s: float = 180.0, max_samples: int = 256) -> None:
        self.radius = max(1.0, float(radius))
        self.half_life_s = max(0.1, float(half_life_s))
        self.ttl_s = max(self.half_life_s, float(ttl_s))
        self.max_samples = max(8, int(max_samples))
        self.samples: dict[object, list[float]] = {}

    def observe(self, monsters: Iterable[dict], now: float) -> None:
        if not _finite(now):
            return
        now_f = float(now)
        for index, monster in enumerate(monsters):
            try:
                x, y = float(monster["x"]), float(monster["y"])
            except (KeyError, TypeError, ValueError):
                continue
            if not all(math.isfinite(v) for v in (x, y)):
                continue
            key = monster.get("track_id")
            if key is None:
                key = ("anonymous", index)
            old = self.samples.get(key)
            weight = min(8.0, (old[3] if old else 0.0) + 1.0)
            self.samples[key] = [x, y, now_f, weight]
        expired = [key for key, sample in self.samples.items()
                   if now_f - sample[2] > self.ttl_s]
        for key in expired:
            self.samples.pop(key, None)
        if len(self.samples) > self.max_samples:
            keep = sorted(self.samples.items(), key=lambda item: item[1][2],
                          reverse=True)[:self.max_samples]
            self.samples = dict(keep)

    def peak(self, now: float, bounds: tuple[float, float]) -> Optional[float]:
        if not _finite(now):
            return None
        try:
            blo, bhi = float(bounds[0]), float(bounds[1])
        except (TypeError, ValueError, IndexError):
            return None
        if not (math.isfinite(blo) and math.isfinite(bhi)) or bhi < blo:
            return None
        now_f = float(now)
        events = []
        active_samples = []
        for x, _y, seen_at, count in self.samples.values():
            age = max(0.0, now_f - seen_at)
            if age > self.ttl_s:
                continue
            weight = count * (0.5 ** (age / self.half_life_s))
            if weight <= 1e-6:
                continue
            lo, hi = max(blo, x - self.radius), min(bhi, x + self.radius)
            if hi < lo:
                continue
            active_samples.append((x, weight))
            events.append((lo, 0, weight))
            events.append((hi, 1, -weight))
        if not events:
            return None
        events.sort(key=lambda item: (item[0], item[1]))
        density = 0.0
        best = -1.0
        segments = []

        def _rec(seg_lo: float, seg_hi: float, val: float) -> None:
            nonlocal best, segments
            if val <= 1e-9:
                return
            if val > best + 1e-9:
                best = val
                segments = [(seg_lo, seg_hi)]
            elif abs(val - best) <= 1e-9:
                segments.append((seg_lo, seg_hi))

        i = 0
        n_ev = len(events)
        while i < n_ev:
            x = events[i][0]
            j = i
            while j < n_ev and events[j][0] == x and events[j][1] == 0:
                density += events[j][2]
                j += 1
            peak_at_x = density
            k = j
            while k < n_ev and events[k][0] == x:
                density += events[k][2]
                k += 1
            if peak_at_x > density + 1e-9:
                _rec(x, x, peak_at_x)
            if k < n_ev and density > 1e-9:
                next_x = events[k][0]
                if next_x > x:
                    _rec(x, next_x, density)
            i = k
        if best <= 0 or not segments:
            return None
        lo, hi = max(segments, key=lambda pair: pair[1] - pair[0])
        mid = min(max((lo + hi) / 2.0, blo), bhi)
        near = [(x, weight) for x, weight in active_samples
                if abs(x - mid) <= self.radius + 1e-6]
        if not near:
            return float(mid)
        centroid = sum(x * weight for x, weight in near) / sum(w for _x, w in near)
        target = 0.65 * mid + 0.35 * centroid
        return float(min(max(target, blo), bhi))


class CombatBrain:
    """外部接管 > 悬崖 > 围栏 > 聚怪；空场先 L3 折返，再 L4 热力蹲守。"""

    def __init__(self, radius: float = 240.0, edge_margin: float = 25.0,
                 center_bias: float = 0.35, arrive_tol: float = 18.0,
                 clear_confirm_s: float = 0.25, camp_delay_s: float = 1.0,
                 early_return_step: float = 120.0,
                 heat_half_life_s: float = 45.0) -> None:
        self.radius = float(radius)
        self.edge_margin = float(edge_margin)
        self.center_bias = float(center_bias)
        self.arrive_tol = max(0.0, float(arrive_tol))
        self.clear_confirm_s = max(0.0, float(clear_confirm_s))
        self.camp_delay_s = max(self.clear_confirm_s, float(camp_delay_s))
        self.early_return_step = max(0.0, float(early_return_step))
        self.heat_half_life_s = float(heat_half_life_s)
        self.map_id = None
        self.platform_id = None
        self.empty_since = None
        self.last_dir = 0
        self.return_target = None
        self.return_used = False
        self.last_seq = None
        self.heatmaps: dict[tuple[str, object], MonsterHeatmap] = {}

    def reset(self) -> None:
        self.empty_since = None
        self.last_dir = 0
        self.return_target = None
        self.return_used = False
        self.last_seq = None

    def update(self, *, now: float, seq=None, map_id: str = "",
               platform_id=None, current_x: float, current_y: float,
               platform_bounds, monsters: Sequence[dict],
               fence: Optional[WorldRect] = None, fence_configured: bool = False,
               external_hold: bool = False, visible_clear: bool = True) -> CombatDecision:
        if external_hold:
            self.reset()
            return CombatDecision("idle", None, "external_takeover", "external")
        if not (_finite(now) and _finite(current_x)):
            return CombatDecision("idle", None, "invalid_state", "combat")
        now = float(now)
        current_x = float(current_x)
        if str(map_id) != str(self.map_id if self.map_id is not None else map_id):
            self.heatmaps.clear()
            self.reset()
        self.map_id = str(map_id)
        if platform_id != self.platform_id:
            self.reset()
            self.platform_id = platform_id
        bounds_without_fence = legal_x_bounds(platform_bounds, None, self.edge_margin)
        if bounds_without_fence is None:
            return CombatDecision("idle", None, "cliff_platform_unknown", "cliff")
        if fence_configured and fence is None:
            return CombatDecision("patrol", None, "fence_unmapped_combat_disabled", "fence")
        bounds = legal_x_bounds(platform_bounds, fence, self.edge_margin)
        if bounds is None:
            return CombatDecision("idle", None, "fence_cliff_empty_intersection", "fence")

        eligible = []
        outside = 0
        for monster in monsters:
            try:
                x, y = float(monster["x"]), float(monster["y"])
            except (KeyError, TypeError, ValueError):
                continue
            if not all(math.isfinite(v) for v in (x, y)):
                continue
            if fence is not None and not fence.contains(x, y):
                outside += 1
                continue
            eligible.append(dict(monster, x=x, y=y))
        fresh = seq is None or seq != self.last_seq
        if fresh:
            self.last_seq = seq
        heat_key = (str(map_id), platform_id)
        heat = self.heatmaps.get(heat_key)
        if heat is None:
            heat = MonsterHeatmap(self.radius, self.heat_half_life_s)
            self.heatmaps[heat_key] = heat
        if fresh:
            heat.observe(eligible, now)

        if eligible:
            self.empty_since = None
            self.return_target = None
            self.return_used = False
            plan = scanline_stand([m["x"] for m in eligible], self.radius,
                                  bounds, current_x, self.center_bias)
            if plan is None:
                return CombatDecision("idle", None, "cliff_no_legal_stand", "cliff")
            outside_bounds = not (bounds[0] <= current_x <= bounds[1])
            need_move = outside_bounds or (
                abs(plan.x - current_x) > self.arrive_tol
                and (plan.current_coverage == 0
                     or plan.coverage > plan.current_coverage)
            )
            direction = 0 if not need_move else (1 if plan.x > current_x else -1)
            if direction:
                self.last_dir = direction
            action = "attack" if not need_move else "engage"
            if need_move and outside_bounds:
                reason = "cliff_or_fence_pullback"
            elif not need_move and abs(plan.x - current_x) > self.arrive_tol:
                reason = "scanline_in_range"
            else:
                reason = "scanline_center_biased"
            return CombatDecision(action, plan.x, reason, "combat",
                                  plan.coverage, plan.current_coverage, plan.covered)

        if outside:
            # 栏外怪不触发追击，也不污染热力；拓扑巡路仍可借道栏外绳梯。
            return CombatDecision("patrol", None, "fence_outside_targets_ignored", "fence")
        if not visible_clear:
            self.empty_since = None
            return CombatDecision("patrol", None, "visible_blind_area_not_clear", "combat")
        if fresh and self.empty_since is None:
            self.empty_since = now
        empty_for = (max(0.0, now - float(self.empty_since))
                     if self.empty_since is not None else 0.0)
        if empty_for < self.clear_confirm_s:
            return CombatDecision("idle", None, "clear_confirm", "combat")

        if self.last_dir and not self.return_used and self.early_return_step > 0:
            target = current_x - self.last_dir * self.early_return_step
            target = min(max(target, bounds[0]), bounds[1])
            if abs(target - current_x) > self.arrive_tol:
                self.return_target = target
            self.return_used = True
        if self.return_target is not None:
            if abs(self.return_target - current_x) > self.arrive_tol:
                return CombatDecision("return", self.return_target,
                                      "L3_visible_clear_early_return", "combat")
            self.return_target = None
        if empty_for < self.camp_delay_s:
            return CombatDecision("idle", None, "clear_before_camp", "combat")
        target = heat.peak(now, bounds)
        reason = "L4_online_heat_peak"
        if target is None:
            target = (bounds[0] + bounds[1]) / 2.0
            reason = "L4_safe_center_no_heat"
        action = "camp" if abs(target - current_x) > self.arrive_tol else "idle"
        return CombatDecision(action, target, reason, "combat")


class AttackCadence:
    """05 §5：转身 → 锁朝向 → 攻击键 → 后摇，按攻速档缩放后摇。

    文档值：转身点按 0.03s + 停顿 0.04s、攻击键 0.06s、后摇
    `attack_delay_sec` 默认 0.35s；近战双手 450~500ms、单手/拳套 300~350ms，
    由 `attack_delay_sec` 直接配，`speed_tier` 只做整体缩放（1.0=基准）。
    """

    def __init__(self, turn_tap_s: float = 0.03, turn_pause_s: float = 0.04,
                 attack_hold_s: float = 0.06, attack_delay_sec: float = 0.35,
                 speed_tier: float = 1.0, min_cooldown_s: float = 0.15):
        self.turn_tap_s = max(0.0, float(turn_tap_s))
        self.turn_pause_s = max(0.0, float(turn_pause_s))
        self.attack_hold_s = max(0.0, float(attack_hold_s))
        self.attack_delay_sec = max(0.0, float(attack_delay_sec))
        self.speed_tier = max(0.1, float(speed_tier))
        self.min_cooldown_s = max(0.0, float(min_cooldown_s))
        self._ready_at = 0.0
        self._attacks = 0

    def cooldown(self) -> float:
        return max(self.min_cooldown_s, self.attack_delay_sec / self.speed_tier)

    def ready(self, now: float) -> bool:
        return float(now) >= self._ready_at

    def remaining(self, now: float) -> float:
        return max(0.0, self._ready_at - float(now))

    def mark(self, now: float) -> float:
        """记账一次攻击，返回下次可用时刻。"""
        self._attacks += 1
        self._ready_at = float(now) + self.cooldown()
        return self._ready_at

    def plan(self, now: float, target_dir=None, facing=None) -> dict:
        """给出这一拍的按键计划；后摇未结束返回 None 计划（不按键）。"""
        if not self.ready(now):
            return {"action": "wait", "cooldown": self.remaining(now),
                    "turn": None, "hold": 0.0, "pause": 0.0}
        turn = None
        if target_dir in ("left", "right") and facing in ("left", "right") \
                and target_dir != facing:
            turn = target_dir
        return {"action": "attack", "cooldown": self.cooldown(), "turn": turn,
                "hold": self.attack_hold_s,
                "pause": self.turn_pause_s if turn else 0.0,
                "turn_tap": self.turn_tap_s if turn else 0.0}

    @property
    def attacks(self) -> int:
        return self._attacks


class LootPlanner:
    """P9-1 / 05 §5：掉落物 → 走到 → 拾取键 → 完成判据。

    掉落物来源由外层给（YOLO 类目 / 模板 / 小地图点都行），本类只做决策：
    就近选目标、超时丢弃、到位才按键、目标消失即算拾取成功。
    """

    def __init__(self, pickup_radius_px: float = 40.0, drop_ttl_s: float = 6.0,
                 max_attempts: int = 2, attack_priority_px: float = 90.0):
        self.pickup_radius_px = max(0.0, float(pickup_radius_px))
        self.drop_ttl_s = max(0.1, float(drop_ttl_s))
        self.max_attempts = max(1, int(max_attempts))
        # 有新鲜怪物贴脸时先打怪再捡物（不影响攻击优先级）
        self.attack_priority_px = max(0.0, float(attack_priority_px))
        # P2-B2: _attempts 存 (count, last_ts)，超过 drop_ttl_s 自动失效重置，
        # 避免按 16px 分桶的屏幕 X 位置整局被永久禁捡。
        self._attempts = {}

    @staticmethod
    def _drop_key(drop, x: Optional[float] = None) -> Optional[str]:
        if not isinstance(drop, dict):
            return None
        raw_id = drop.get("id")
        if raw_id is not None and str(raw_id) != "":
            return str(raw_id)
        if x is not None and _finite(x):
            return "%d" % round(float(x))
        try:
            fx = float(drop.get("x"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fx):
            return None
        return "%d" % round(fx)

    def _attempt_count(self, key: str, now: float) -> int:
        rec = self._attempts.get(key)
        if rec is None:
            return 0
        now_f = float(now)
        if isinstance(rec, tuple):
            cnt, ts = rec
            if ts is None:
                self._attempts[key] = (int(cnt), now_f)
                return int(cnt)
            if (now_f - float(ts)) > self.drop_ttl_s:
                self._attempts.pop(key, None)
                return 0
            return int(cnt)
        self._attempts[key] = (int(rec), now_f)
        return int(rec)

    def candidates(self, drops, player, now: float):
        try:
            px = float(player[0])
            now_f = float(now)
        except (TypeError, ValueError, IndexError):
            return []
        if not (math.isfinite(px) and math.isfinite(now_f)):
            return []
        # 顺手清理已过期的尝试记录
        for k in list(self._attempts.keys()):
            self._attempt_count(k, now_f)
        out = []
        for drop in drops or []:
            if not isinstance(drop, dict):
                continue
            try:
                x = float(drop.get("x"))
                born = float(drop.get("ts", now_f))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(x) and math.isfinite(born)):
                continue
            if now_f - born > self.drop_ttl_s:
                continue
            key = self._drop_key(drop, x)
            if not key:
                continue
            if self._attempt_count(key, now_f) >= self.max_attempts:
                continue
            out.append({"id": key, "x": x, "dist": abs(x - px),
                        "drop": drop})
        out.sort(key=lambda item: (item["dist"], item["id"]))
        return out

    def next_target(self, drops, player, now: float,
                    fresh_monster_distance=None):
        """返回最近有效掉落物；贴脸怪优先时返回 None（先打完再捡）。"""
        if fresh_monster_distance is not None \
                and _finite(fresh_monster_distance) \
                and float(fresh_monster_distance) <= self.attack_priority_px:
            return None
        found = self.candidates(drops, player, now)
        return found[0] if found else None

    def plan(self, target, player) -> dict:
        """到位才按拾取键；否则给出走位目标。"""
        if not target:
            return {"action": "idle", "walk_to": None, "press": None}
        dist = abs(float(target["x"]) - float(player[0]))
        if dist <= self.pickup_radius_px:
            return {"action": "pickup", "walk_to": None, "press": target["id"],
                    "hold": 0.0}
        return {"action": "walk", "walk_to": float(target["x"]), "press": None}

    def note_attempt(self, target_id: str, now: float | None = None) -> bool:
        """记一次拾取尝试；返回 False 表示该目标暂放弃（过 drop_ttl_s 后自动重置）。"""
        key = str(target_id)
        ts = float(now) if (now is not None and _finite(now)) else None
        if ts is not None:
            for k in list(self._attempts.keys()):
                if k != key:
                    self._attempt_count(k, ts)
        prev = self._attempts.get(key)
        if isinstance(prev, tuple):
            cnt, old_ts = prev
            if ts is not None and old_ts is not None and (ts - old_ts) > self.drop_ttl_s:
                cnt = 0
        else:
            cnt = int(prev or 0)
        cnt += 1
        self._attempts[key] = (cnt, ts)
        return cnt < self.max_attempts

    def confirm(self, target_id: str, drops) -> bool:
        """目标从掉落列表消失即认为拾取成功。"""
        key = str(target_id)
        for drop in drops or []:
            if self._drop_key(drop) == key:
                return False
        self._attempts.pop(key, None)
        return True


def _selftest() -> None:
    def expect(condition, message):
        if not condition:
            raise AssertionError(message)

    # 1. 攻击节拍：转身才点按；后摇按攻速档缩放；冷却内不重复攻击。
    cad = AttackCadence(attack_delay_sec=0.35, speed_tier=1.0)
    expect(abs(cad.cooldown() - 0.35) < 1e-9, "基准后摇应为 attack_delay_sec")
    fast = AttackCadence(attack_delay_sec=0.50, speed_tier=2.0)
    expect(abs(fast.cooldown() - 0.25) < 1e-9, "高攻速档应缩短后摇")
    slow = AttackCadence(attack_delay_sec=0.10, speed_tier=10.0)
    expect(abs(slow.cooldown() - slow.min_cooldown_s) < 1e-9,
           "后摇不得低于 min_cooldown_s")
    plan = cad.plan(now=0.0, target_dir="left", facing="right")
    expect(plan["action"] == "attack" and plan["turn"] == "left"
           and abs(plan["turn_tap"] - 0.03) < 1e-9
           and abs(plan["pause"] - 0.04) < 1e-9
           and abs(plan["hold"] - 0.06) < 1e-9,
           "转身/停顿/攻击键时长未按文档值")
    expect(cad.plan(now=0.0, target_dir="right", facing="right")["turn"] is None,
           "同向不该空转一次转身")
    ready_at = cad.mark(0.0)
    expect(abs(ready_at - 0.35) < 1e-9, "mark 未按后摇安排下次可用")
    expect(cad.plan(now=0.10)["action"] == "wait", "后摇内不应再攻击")
    expect(abs(cad.plan(now=0.10)["cooldown"] - 0.25) < 1e-9,
           "后摇剩余时间算错")
    expect(cad.plan(now=0.36)["action"] == "attack", "后摇结束应可攻击")
    expect(cad.attacks == 1, "攻击计数错误")

    # 2. 拾取：就近、过期丢弃、贴脸怪优先、到位按键、消失即成功、失败两次放弃。
    loot = LootPlanner(pickup_radius_px=40.0, drop_ttl_s=6.0, max_attempts=2)
    drops = [{"id": "a", "x": 300.0, "ts": 0.0},
             {"id": "b", "x": 120.0, "ts": 0.0},
             {"id": "old", "x": 110.0, "ts": -99.0}]
    player = (100.0, 0.0)
    target = loot.next_target(drops, player, now=1.0)
    expect(target and target["id"] == "b", "应就近选掉落物且忽略过期目标")
    expect(loot.plan(target, (0.0, 0.0))["action"] == "walk", "远处目标应走位")
    near = (130.0, 0.0)
    expect(loot.plan(target, near)["action"] == "pickup", "进入拾取半径应按键")
    expect(loot.next_target(drops, player, now=1.0,
                            fresh_monster_distance=50.0) is None,
           "贴脸怪存在时应先打怪再拾取")
    expect(loot.note_attempt("b") is True, "第一次失败仍应重试")
    expect(loot.note_attempt("b") is False, "第二次失败应放弃该目标")
    expect(all(c["id"] != "b" for c in loot.candidates(drops, player, 1.0)),
           "放弃的目标不应再被选中")
    expect(loot.confirm("a", [{"id": "a", "x": 300.0}]) is False,
           "目标仍在时不应判拾取成功")
    expect(loot.confirm("a", []) is True, "目标消失应判拾取成功")

    print("[self-test] AttackCadence/LootPlanner 全绿：转身节拍/后摇缩放/"
          "就近拾取/贴脸怪优先/超时与放弃/消失确认")


if __name__ == "__main__":
    _selftest()
