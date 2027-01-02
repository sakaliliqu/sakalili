"""P9：全局 BotState、跨图确认、检测批 generation。

三块内容都只做「纯逻辑 + 可注入时钟」，不读配置、不碰按键，方便离线硬断言：

- `BotState` / `BotStateMachine`：05 §2.1 的七态全局生命周期，`PatrolPhase`
  作为它的子状态机；只负责合法迁移与按观测给出建议态。
- `MapTransitionGuard`：04 §6 步骤 3/4，进门 → `Up` → 切图确认
  （canvas 尺寸优先，OCR 仅在门口 200px 内按需请求）。
- `DetectionGeneration`：03 §8.2，切图/换分辨率后递增 generation，
  丢弃晚到的旧图检测批，避免幽灵怪。
"""
from __future__ import annotations

import time
from enum import Enum
from typing import Iterable, List, Optional


class BotState(Enum):
    """05 §2.1 七态。"""
    IDLE = "空闲"
    PATROLLING = "巡逻中"
    APPROACHING = "靠近怪物"
    ATTACKING = "攻击歼灭"
    LOOTING = "拾取物品"
    UNSTUCK = "卡死脱困"
    ATTACK_ONLY_WAIT = "仅攻击待命"


# 合法迁移表：把「谁能进谁」写死，避免宿主两条链路各改各的。
LEGAL_TRANSITIONS = {
    BotState.IDLE: {BotState.PATROLLING, BotState.APPROACHING, BotState.ATTACKING,
                    BotState.ATTACK_ONLY_WAIT, BotState.UNSTUCK},
    BotState.PATROLLING: {BotState.APPROACHING, BotState.ATTACKING,
                          BotState.ATTACK_ONLY_WAIT, BotState.UNSTUCK, BotState.IDLE},
    BotState.APPROACHING: {BotState.ATTACKING, BotState.PATROLLING,
                           BotState.ATTACK_ONLY_WAIT, BotState.UNSTUCK, BotState.IDLE},
    BotState.ATTACKING: {BotState.LOOTING, BotState.PATROLLING, BotState.APPROACHING,
                         BotState.ATTACK_ONLY_WAIT, BotState.UNSTUCK, BotState.IDLE},
    BotState.LOOTING: {BotState.PATROLLING, BotState.APPROACHING, BotState.ATTACKING,
                       BotState.ATTACK_ONLY_WAIT, BotState.UNSTUCK, BotState.IDLE},
    BotState.UNSTUCK: {BotState.PATROLLING, BotState.ATTACK_ONLY_WAIT, BotState.IDLE},
    BotState.ATTACK_ONLY_WAIT: {BotState.ATTACKING, BotState.PATROLLING,
                                BotState.UNSTUCK, BotState.IDLE},
}


class BotStateMachine:
    """全局状态机：只判合法性与给建议，不执行动作。"""

    def __init__(self, state: BotState = BotState.IDLE,
                 attack_only_wait: bool = False):
        self.state = BotState(state)
        self.attack_only_wait = bool(attack_only_wait)
        self.history: List[tuple] = []

    def can(self, target: BotState) -> bool:
        target = BotState(target)
        if target == self.state:
            return True
        return target in LEGAL_TRANSITIONS.get(self.state, set())

    def set(self, target: BotState, reason: str = "", now=None,
            force: bool = False) -> bool:
        """返回是否真的发生了切换；非法迁移默认忽略（force=True 才强改）。"""
        target = BotState(target)
        if target == self.state:
            return False
        if not force and not self.can(target):
            return False
        self.history.append((self.state, target, str(reason), now))
        if len(self.history) > 64:
            del self.history[:-64]
        self.state = target
        return True

    def suggest(self, signals: dict) -> BotState:
        """05 状态图 + §5.1 分流的纯函数版本。

        signals 允许的键：
        `stuck` / `attack_only_wait` / `patrol_enabled` / `fresh_in_box` /
        `approach_target` / `loot_available` / `target_lost`。
        优先级：卡死 > 拾取 > 攻击 > 靠近 > 巡逻（与 05 §3 攻击最高优先一致，
        但卡死属于安全底线，必须先脱困再谈输出）。
        """
        if signals.get("stuck"):
            return BotState.UNSTUCK
        if signals.get("attack_only_wait", self.attack_only_wait):
            # 原地炮台：贴脸怪照样打，只是不巡逻
            if signals.get("fresh_in_box"):
                return BotState.ATTACKING
            return BotState.ATTACK_ONLY_WAIT
        if signals.get("fresh_in_box"):
            return BotState.ATTACKING
        if signals.get("loot_available") and self.state in (BotState.ATTACKING, BotState.LOOTING):
            return BotState.LOOTING
        if signals.get("approach_target") and signals.get("patrol_enabled", True):
            return BotState.APPROACHING
        if signals.get("patrol_enabled", True):
            return BotState.PATROLLING
        return BotState.IDLE

    def tick(self, signals: dict, now=None) -> BotState:
        """按建议态做一次合法迁移；被拒绝时保持原态。"""
        target = self.suggest(signals or {})
        self.set(target, "suggest", now)
        return self.state


class DetectionGeneration:
    """03 §8.2：检测批带 generation，旧批晚到时直接丢弃。"""

    def __init__(self, value: int = 0):
        self.value = int(value)

    def bump(self, reason: str = "") -> int:
        self.value += 1
        return self.value

    def is_stale(self, batch_generation: Optional[int]) -> bool:
        """批次代次低于当前即视为旧图残留。None 视为未知代次，按旧批处理。"""
        if batch_generation is None:
            return False
        return int(batch_generation) < self.value

    def filter(self, detections: Iterable[dict]) -> List[dict]:
        return [d for d in (detections or [])
                if not self.is_stale(d.get("generation"))]


class MapTransitionGuard:
    """04 §6：过门后必须确认切图成功，再加载新图拓扑。

    确认顺序：canvas 尺寸变化 > 地图 id 变化 > OCR 结果；
    OCR 只在门口 `ocr_trigger_range_px` 内按需请求，且由哨兵线程消费。
    """

    PENDING = "pending"
    CONFIRMED = "confirmed"
    TIMEOUT = "timeout"

    def __init__(self, ocr_trigger_range_px: float = 200.0,
                 confirm_timeout_s: float = 2.5, ocr_enabled: bool = False,
                 canvas_tol_px: float = 4.0):
        self.ocr_trigger_range_px = max(0.0, float(ocr_trigger_range_px))
        self.confirm_timeout_s = max(0.1, float(confirm_timeout_s))
        self.ocr_enabled = bool(ocr_enabled)
        self.canvas_tol_px = max(0.0, float(canvas_tol_px))
        self.active = False
        self.started_at = 0.0
        self.portal_x = 0.0
        self.canvas = None
        self.map_id = ""
        self.target_map_id = ""
        self.ocr_requested = False
        self.result = ""

    def begin(self, portal_x: float, now=None, canvas=None, map_id: str = "",
              player_x: Optional[float] = None,
              target_map_id: str = "") -> None:
        self.active = True
        self.started_at = time.monotonic() if now is None else float(now)
        self.portal_x = float(portal_x)
        self.canvas = tuple(canvas) if canvas else None
        self.map_id = str(map_id or "")
        self.target_map_id = str(target_map_id or "")
        self.ocr_requested = False
        self.result = self.PENDING
        if player_x is not None and abs(float(player_x) - self.portal_x) > self.ocr_trigger_range_px:
            # 还离得远：本次不请求 OCR，等真正贴门再问
            self.ocr_requested = False

    def needs_ocr(self, player_x: Optional[float] = None) -> bool:
        if not self.active or not self.ocr_enabled:
            return False
        if player_x is not None:
            if abs(float(player_x) - self.portal_x) > self.ocr_trigger_range_px:
                return False
        if self.ocr_requested:
            return False
        self.ocr_requested = True
        return True

    def _canvas_changed(self, canvas) -> bool:
        if not canvas or not self.canvas:
            return False
        if len(canvas) != len(self.canvas):
            return True
        return any(abs(float(a) - float(b)) > self.canvas_tol_px
                   for a, b in zip(canvas, self.canvas))

    def on_frame(self, now=None, canvas=None, map_id: Optional[str] = None,
                 ocr_map_id: Optional[str] = None) -> str:
        """每帧喂一次观测；返回 pending / confirmed / timeout。"""
        if not self.active:
            return ""
        now = time.monotonic() if now is None else float(now)
        if canvas and self._canvas_changed(canvas):
            self.active = False
            self.result = self.CONFIRMED
            return self.result
        if map_id and self.map_id and str(map_id) != self.map_id:
            self.active = False
            self.result = self.CONFIRMED
            return self.result
        if ocr_map_id and self.target_map_id and str(ocr_map_id) == self.target_map_id:
            self.active = False
            self.result = self.CONFIRMED
            return self.result
        if now - self.started_at >= self.confirm_timeout_s:
            self.active = False
            self.result = self.TIMEOUT
            return self.result
        return self.PENDING


def _selftest() -> None:
    def expect(condition, message):
        if not condition:
            raise AssertionError(message)

    # 1. 七态合法迁移：巡逻不能直接进拾取以外的非法态，卡死可回巡逻。
    sm = BotStateMachine()
    expect(sm.set(BotState.PATROLLING), "IDLE 应能进 PATROLLING")
    expect(not sm.set(BotState.LOOTING, "巡逻不能直接捡物"),
           "PATROLLING→LOOTING 不该被无脑放行")
    # 上面这条按文档 05 状态图 PATROLLING 不能直接 LOOTING（须经 ATTACKING）
    expect(sm.set(BotState.ATTACKING), "PATROLLING 应能进 ATTACKING")
    expect(sm.set(BotState.LOOTING), "ATTACKING 应能进 LOOTING")
    expect(sm.set(BotState.UNSTUCK), "拾取中卡死应能进 UNSTUCK")
    expect(sm.set(BotState.PATROLLING), "UNSTUCK 脱困后应回 PATROLLING")
    expect(len(sm.history) == 5, "迁移历史条数错误")

    # 2. 建议态优先级：卡死 > 拾取 > 攻击 > 靠近 > 巡逻。
    sm2 = BotStateMachine(BotState.ATTACKING)
    expect(sm2.suggest({"stuck": True}) == BotState.UNSTUCK, "卡死优先级最高")
    expect(sm2.suggest({"loot_available": True}) == BotState.LOOTING, "攻击后应进拾取")
    expect(sm2.suggest({"fresh_in_box": True}) == BotState.ATTACKING, "盒内新鲜怪必须攻击")
    expect(sm2.suggest({"approach_target": True}) == BotState.APPROACHING, "同层远怪应靠近")
    expect(sm2.suggest({"patrol_enabled": False}) == BotState.IDLE, "关闭巡逻应回 IDLE")
    sm3 = BotStateMachine(BotState.ATTACK_ONLY_WAIT, attack_only_wait=True)
    expect(sm3.suggest({}) == BotState.ATTACK_ONLY_WAIT, "炮台模式保持待命")
    expect(sm3.suggest({"fresh_in_box": True}) == BotState.ATTACKING, "炮台贴脸照样打")

    # 3. generation：旧批丢弃、新批放行、None 视为未知不拦。
    gen = DetectionGeneration()
    expect(not gen.is_stale(0), "初始代次不应判旧")
    gen.bump("换图")
    expect(gen.is_stale(0), "换图后旧批应判旧")
    expect(not gen.is_stale(1) and not gen.is_stale(None), "新批/未知批不应被拦")
    kept = gen.filter([{"generation": 0}, {"generation": 1}, {}])
    expect(len(kept) == 2, "generation.filter 应只丢旧批")

    # 4. 跨图确认：canvas 变化优先、超时、OCR 按需且只在门口请求。
    g = MapTransitionGuard(ocr_trigger_range_px=200.0, confirm_timeout_s=2.5,
                           ocr_enabled=True)
    g.begin(100.0, now=0.0, canvas=(127, 70), map_id="30000",
            target_map_id="40000")
    expect(not g.needs_ocr(player_x=900.0), "离门 800px 不应请求 OCR")
    expect(g.needs_ocr(player_x=150.0), "贴门 50px 应请求一次 OCR")
    expect(not g.needs_ocr(player_x=150.0), "同一次过门不应重复请求 OCR")
    expect(g.on_frame(now=1.0, canvas=(127, 70)) == MapTransitionGuard.PENDING,
           "尺寸未变时应保持 pending")
    expect(g.on_frame(now=1.2, canvas=(140, 70)) == MapTransitionGuard.CONFIRMED,
           "canvas 尺寸变化应立即确认切图")
    g.begin(100.0, now=0.0, canvas=(127, 70), map_id="30000")
    expect(g.on_frame(now=0.5, map_id="30000") == MapTransitionGuard.PENDING,
           "地图 id 未变不应确认")
    expect(g.on_frame(now=0.6, map_id="40000") == MapTransitionGuard.CONFIRMED,
           "地图 id 变化应确认")
    g.begin(100.0, now=0.0, canvas=(127, 70))
    expect(g.on_frame(now=3.0) == MapTransitionGuard.TIMEOUT, "超时应报 timeout")
    g.begin(100.0, now=0.0, canvas=None)
    expect(g.on_frame(now=0.2, ocr_map_id="40000") == MapTransitionGuard.PENDING,
           "无目标地图时 OCR 结果不应乱确认")

    print("[self-test] BotState/MapTransitionGuard/Generation 全绿："
          "七态合法迁移/建议优先级/generation 丢旧批/切图确认与 OCR 按需")


if __name__ == "__main__":
    _selftest()
