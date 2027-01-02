# -*- coding: utf-8 -*-
"""P9 协调层：统一接入 BotStateMachine、DetectionGeneration、LootPlanner 与 MapTransitionGuard。

设计目标：
- 把原本独立的 P9 纯逻辑模块（fullmap_state.py / fullmap_combat.py）以单一协调器
  ``P9Coordinator`` 接入全图巡路主循环，同时避免继续膨胀 demo_follow_me.py。
- 纯 Python 标准库实现，零 GUI 依赖，便于在 tools/run_patrol_tests.py 中离线回归测试。
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from typing import Callable, Optional

from fullmap_combat import LootPlanner
from fullmap_state import (
    BotState,
    BotStateMachine,
    DetectionGeneration,
    MapTransitionGuard,
)


class P9Coordinator:
    """P9 全局状态仲裁 + 掉落拾取规划 + 检测代次过滤 + 切图确认。"""

    def __init__(
        self,
        *,
        pickup_radius_px: float = 40.0,
        drop_ttl_s: float = 6.0,
        max_loot_attempts: int = 2,
        attack_priority_px: float = 90.0,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.bot_sm = BotStateMachine(BotState.IDLE)
        self.gen = DetectionGeneration(0)
        self.loot = LootPlanner(
            pickup_radius_px=pickup_radius_px,
            drop_ttl_s=drop_ttl_s,
            max_attempts=max_loot_attempts,
            attack_priority_px=attack_priority_px,
        )
        self.map_guard = MapTransitionGuard()
        self._log = log or (lambda _msg: None)
        self._last_map_id: str = ""
        self._active_loot_id: Optional[str] = None
        self._last_loot_press_at: float = 0.0

    # ------------------------------------------------------------------ #
    # 切图与检测代次同步
    # ------------------------------------------------------------------ #
    def sync_generation(self, map_id: str = "", locator_gen: Optional[int] = None) -> int:
        """同步地图 id 与宿主 locator generation；宿主提供代次时以宿主为唯一权威源，避免本地多自增导致拒收新帧。"""
        mid = "" if map_id is None else str(map_id).strip()
        if mid.isdigit():
            mid = str(int(mid))
        map_changed = bool(mid and self._last_map_id and mid != self._last_map_id)
        if map_changed:
            self._active_loot_id = None
            self.loot._attempts.clear()
        applied_host_gen = False
        if locator_gen is not None:
            try:
                g = int(locator_gen)
                if g > self.gen.value:
                    self.gen.value = g
                applied_host_gen = True
            except (TypeError, ValueError):
                applied_host_gen = False
        if map_changed and not applied_host_gen:
            self.gen.bump(f"换图 {self._last_map_id}->{mid}")
        if map_changed:
            self._log(f"[P9·代次] 切图 {self._last_map_id} → {mid}，generation={self.gen.value}")
        if mid:
            self._last_map_id = mid
        return self.gen.value

    def is_stale_generation(self, batch_gen: Optional[int]) -> bool:
        return self.gen.is_stale(batch_gen)

    # ------------------------------------------------------------------ #
    # 掉落物提取与拾取规划
    # ------------------------------------------------------------------ #
    @staticmethod
    def extract_drops(detections, prefixes=("drop", "item", "meso"),
                      now: Optional[float] = None) -> list[dict]:
        """从 YOLO 检测列表提取掉落物条目，转换成 LootPlanner 所需格式（统一 monotonic 时钟）。"""
        ts = time.monotonic() if now is None else float(now)
        if isinstance(prefixes, str):
            prefixes = (prefixes,)
        prefs = tuple(str(p).strip().lower() for p in (prefixes or ()) if str(p).strip())
        if not prefs:
            return []
        drops: list[dict] = []
        for idx, det in enumerate(detections or ()):
            _zone = getattr(det, "zone", None)
            if _zone is None and isinstance(det, dict):
                _zone = det.get("zone")
            if _zone is not None and str(_zone).strip().lower() == "outer_zoom":
                continue
            name = str(getattr(det, "name", None)
                       or (det.get("name") if isinstance(det, dict) else "")).strip().lower()
            if not name or not any(name.startswith(p) for p in prefs):
                continue
            sc = getattr(det, "screen_center", None)
            if sc is None and isinstance(det, dict):
                sc = det.get("screen_center")
            sv = getattr(det, "screen_valid", None)
            if sv is None and isinstance(det, dict):
                sv = det.get("screen_valid")
            if sv is False:
                continue
            if isinstance(sc, (tuple, list)) and len(sc) >= 2:
                cx, cy = sc[0], sc[1]
            else:
                cx = getattr(det, "cx", None)
                if cx is None and isinstance(det, dict):
                    cx = det.get("cx")
                cy = getattr(det, "cy", None)
                if cy is None and isinstance(det, dict):
                    cy = det.get("cy")
            if cx is None:
                continue
            try:
                x = float(cx)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(x):
                continue
            try:
                y = float(cy) if cy is not None else None
                if y is not None and not math.isfinite(y):
                    y = None
            except (TypeError, ValueError):
                y = None
            # 以类别 + 量化坐标生成稳定 key，便于 confirm() 判定目标是否消失
            key = f"{name}@{int(round(x / 16.0)) * 16}"
            drops.append({"id": key, "x": x, "cy": y, "ts": ts, "idx": idx})
        return drops

    def arbitrate(
        self,
        *,
        stuck: bool = False,
        attack_only_wait: bool = False,
        patrol_enabled: bool = True,
        fresh_in_box: bool = False,
        approach_target: bool = False,
        drops: Optional[list[dict]] = None,
        player_x: Optional[float] = None,
        fresh_monster_distance: Optional[float] = None,
        loot_enabled: bool = False,
        now: Optional[float] = None,
    ) -> dict:
        """每帧统一仲裁 BotState，并在 LOOTING 态给出拾取动作计划。"""
        t = time.monotonic() if now is None else float(now)
        drops = list(drops or ())
        loot_target = None
        loot_plan = {"action": "idle", "walk_to": None, "press": None}

        px_f: Optional[float] = None
        if player_x is not None:
            try:
                val = float(player_x)
                if math.isfinite(val):
                    px_f = val
            except (TypeError, ValueError):
                px_f = None

        if loot_enabled and self._active_loot_id is not None:
            if self.loot.confirm(self._active_loot_id, drops):
                self._active_loot_id = None

        if loot_enabled and drops and px_f is not None:
            loot_target = self.loot.next_target(
                drops, (px_f, 0.0), now=t,
                fresh_monster_distance=fresh_monster_distance,
            )

        prev_state = self.bot_sm.state
        signals = {
            "stuck": bool(stuck),
            "attack_only_wait": bool(attack_only_wait),
            "patrol_enabled": bool(patrol_enabled),
            "fresh_in_box": bool(fresh_in_box),
            "approach_target": bool(approach_target),
            "loot_available": bool(loot_target is not None),
        }
        cur_state = self.bot_sm.tick(signals, now=t)
        if cur_state != prev_state:
            self._log(f"[P9·状态] {prev_state.value} → {cur_state.value}")

        if cur_state == BotState.LOOTING and loot_target is not None and px_f is not None:
            loot_plan = self.loot.plan(loot_target, (px_f, 0.0))
            self._active_loot_id = str(loot_target["id"])
        elif cur_state != BotState.LOOTING:
            self._active_loot_id = None

        return {
            "state": cur_state,
            "state_name": cur_state.value,
            "changed": cur_state != prev_state,
            "loot_target": loot_target,
            "loot_plan": loot_plan,
            "generation": self.gen.value,
        }

    def note_loot_attempt(self, target_id: str, now: Optional[float] = None) -> bool:
        t = time.monotonic() if now is None else float(now)
        self._last_loot_press_at = t
        return self.loot.note_attempt(target_id, now=t)


# ---------------------------------------------------------------------- #
# 全图巡路动作边过滤与规划路径发布（从 demo_follow_me.py 抽离）
# ---------------------------------------------------------------------- #
def filter_action_types(graph, allow_jump_grab: bool,
                        allow_rope_jump: bool, allow_long_drop: bool):
    """按动作类型总开关过滤 PlatformGraph 的边，返回新子图（全开时原样返回）。"""
    if graph is None or (allow_jump_grab and allow_rope_jump and allow_long_drop):
        return graph
    disallowed = set()
    if not allow_jump_grab:
        disallowed.add("JUMP_GRAB")
    if not allow_rope_jump:
        disallowed.update(("JUMP_ROPE_LEFT", "JUMP_ROPE_RIGHT"))
    if not allow_long_drop:
        disallowed.update(("JUMP_LEFT_LONG_DROP", "JUMP_RIGHT_LONG_DROP"))
    try:
        from fullmap_graph import PlatformGraph
    except Exception:
        return graph
    new_edges = [e for e in getattr(graph, "edges", ())
                 if str(getattr(e, "action", "")) not in disallowed]
    return PlatformGraph(
        str(getattr(graph, "map_id", "") or ""),
        dict(graph.nodes),
        list(getattr(graph, "ladders", ())),
        new_edges,
        portals=list(getattr(graph, "portals", ())),
        has_life_data=bool(getattr(graph, "has_life_data", False)),
        mob_rate=float(getattr(graph, "mob_rate", 1.0) or 1.0),
    )


def publish_patrol_path(state: dict, fsm, cur_pid, out_dir: str,
                        log_fn: Optional[Callable[[str], None]] = None,
                        live_mobs: Optional[list] = None) -> None:
    """把当前规划路径与实时 YOLO 世界怪点写入共享内存与 JSON，供画布面板实时叠加。"""
    now = time.monotonic()
    path_edges = list(getattr(fsm, "path", None) or ())
    if not path_edges:
        path_edges = list(getattr(fsm, "saved_path", None) or ())
    if not path_edges:
        cur_edge = getattr(fsm, "edge", None)
        if cur_edge is not None:
            path_edges = [cur_edge]
    pids: list[int] = []
    if cur_pid is not None:
        try:
            pids.append(int(cur_pid))
        except (TypeError, ValueError):
            pass
    elif path_edges:
        raw_from = getattr(path_edges[0], "from_id", None)
        if raw_from is None:
            raw_from = getattr(path_edges[0], "from_pid", None)
        if raw_from is not None:
            try:
                pids.append(int(raw_from))
            except (TypeError, ValueError):
                pass
    for edge in path_edges:
        try:
            raw_to = getattr(edge, "to_id", None)
            if raw_to is None:
                raw_to = getattr(edge, "to_pid", None)
            if raw_to is None:
                continue
            to_pid = int(raw_to)
            if not pids or pids[-1] != to_pid:
                pids.append(to_pid)
        except (TypeError, ValueError):
            continue
    target_pid = getattr(fsm, "target_pid", None)
    if target_pid is None:
        target_pid = getattr(fsm, "saved_target_pid", None)
    if target_pid is None and len(pids) >= 2:
        target_pid = pids[-1]
    action = str(getattr(path_edges[0], "action", "")) if path_edges else ""
    mobs_clean: list = []
    mobs_sig_items: list = []
    for item in (live_mobs or ())[:40]:
        try:
            wx = round(float(item[0]), 1)
            wy = round(float(item[1]), 1)
            mpid = int(item[2]) if len(item) >= 3 and item[2] is not None else None
            if not (math.isfinite(wx) and math.isfinite(wy)):
                continue
            mobs_clean.append([wx, wy, mpid])
            mobs_sig_items.append((int(round(wx / 8.0)), int(round(wy / 8.0)), mpid))
        except (TypeError, ValueError, IndexError):
            continue
    sig = (tuple(pids), target_pid, action, tuple(mobs_sig_items))
    last_at = state.get("_patrol_path_at")
    if last_at is not None:
        elapsed = now - float(last_at)
        if sig == state.get("_patrol_path_sig") and elapsed < 0.5:
            return
        if elapsed < 0.20:
            return
    prev_pids = (state.get("_patrol_path_sig") or (None,))[0]
    state["_patrol_path_sig"] = sig
    state["_patrol_path_at"] = now
    if log_fn is not None and len(pids) >= 2 and tuple(pids) != prev_pids:
        try:
            log_fn("[全图·路径] %s（共 %d 步）" % (
                " → ".join("P%d" % p for p in pids), len(pids) - 1))
        except Exception:
            pass
    payload = {
        "path": pids,
        "target_pid": target_pid,
        "action": action,
        "live_mobs": mobs_clean,
        "ts": time.time(),
    }
    out_path = os.path.join(out_dir, "patrol_path.json")
    shm_ok = False
    try:
        from app import shm_ipc as _shm_ipc
        shm_ok = bool(_shm_ipc.write_channel(out_path, payload, size=16384))
    except Exception:
        shm_ok = False
    if shm_ok and os.environ.get("YSD_JSON_BACKUP", "").strip().lower() not in ("1", "true", "yes", "on"):
        return
    tmp = f"{out_path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        os.makedirs(out_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, allow_nan=False)
        for _attempt in range(3):
            try:
                os.replace(tmp, out_path)
                break
            except PermissionError:
                if _attempt == 2:
                    raise
                time.sleep(0.01)
    except (OSError, ValueError):
        try:
            os.unlink(tmp)
        except OSError:
            pass
