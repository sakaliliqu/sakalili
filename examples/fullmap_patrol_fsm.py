"""全图巡路 · 八阶段平台巡逻状态机（从 fullmap_motion.py 拆分）。"""
from __future__ import annotations

import math
import random
import threading
import time
from enum import Enum
from typing import Optional

import fullmap_motion as _fm
from fullmap_motion import (
    ALIGN_TOL,
    DWELL_BIAS_FORWARD_PX,
    DWELL_DANGER_RADIUS_PX,
    DWELL_LOOKAHEAD_GAP_PX,
    DWELL_MIN_SPAN_PX,
    DWELL_NEAR_MAX_FRAC,
    DWELL_NEAR_MAX_PX,
    DWELL_POINT_MODE_ARRIVAL_BIAS,
    DWELL_POINT_MODE_CENTER,
    DWELL_POINT_TRIES,
    DWELL_REPEAT_SHIFT_PX,
    DWELL_STAY_PROB,
    INTERRUPT_COOLDOWN_S,
    INTERRUPT_OBSERVE_S,
    INTERRUPT_WAIT_MAX_S,
    KEY_LEFT,
    KEY_RIGHT,
    NO_REACHABLE_BACKOFF_S,
    PID_UNKNOWN_RECOVER_S,
    PID_UNKNOWN_WAIT_S,
    ROPE_SNAP_X_TOL,
    ROPE_STUCK_S,
    V5_FIT_Y_TOL,
    VERIFY_LANDING_EXTEND_S,
    WALK_TIMEOUT,
    WALK_TOL,
    _dwell_range_pair,
    effective_safe_margin,
)

class PatrolPhase(Enum):
    OBSERVE = "OBSERVE"
    PLAN = "PLAN"
    EXECUTE = "EXECUTE"
    VERIFY = "VERIFY"
    RECOVER = "RECOVER"
    ARRIVED = "ARRIVED"
    POSITIONING = "POSITIONING"
    DWELLING = "DWELLING"


class AsyncMotionRunner:
    """非阻塞动作执行器：把同步动作原语放到独立后台线程运行，主循环每帧 O(1) 轮询。

    P2-B1 并发安全：
    - 每次 start() 递增 _run_id，旧线程收尾时若 run_id 不匹配绝不回写新任务状态；
    - cancel() 超时后若旧线程仍存活，保持 _running=True 拒绝重复 start()，
      彻底杜绝两个运动线程同时操作同一个 driver 并发抢键。
    """

    def __init__(self) -> None:
        self._threading = threading
        self._lock = threading.Lock()
        self._thread = None
        self._running = False
        self._finished = False
        self._ok = False
        self._error = None
        self._run_id = 0

    def is_running(self) -> bool:
        with self._lock:
            t = self._thread
            if t is None:
                return False
            if t.is_alive():
                return True
            return self._running

    def start(self, fn) -> bool:
        with self._lock:
            if self._running or (self._thread is not None and self._thread.is_alive()):
                return False
            self._run_id += 1
            my_id = self._run_id
            self._running = True
            self._finished = False
            self._ok = False
            self._error = None

            def _worker():
                ok = False
                err = None
                try:
                    ok = bool(fn())
                except BaseException as exc:  # noqa: BLE001 - 捕获含 PhysicalOutputLost/ScriptStopped 的异常交由主线程重抛
                    err = exc
                    ok = False
                finally:
                    with self._lock:
                        if my_id == self._run_id:
                            self._ok = ok
                            self._error = err
                            self._running = False
                            self._finished = True
                        elif self._thread is t:
                            # 已被 cancel() 作废的旧线程终于退出：释放句柄与占用标记
                            if err is not None and not isinstance(err, Exception) and self._error is None:
                                self._error = err
                            self._running = False
                            self._thread = None

            t = self._threading.Thread(
                target=_worker, name="fullmap-motion-exec", daemon=True)
            self._thread = t
            t.start()
            return True

    def poll(self):
        """返回 (finished, ok, error)；finished=True 时消费本次结果。"""
        with self._lock:
            if not self._finished:
                return False, False, None
            ok = self._ok
            err = self._error
            self._finished = False
            self._error = None
            self._thread = None
            return True, ok, err

    def cancel(self, motion, timeout_s: float = 0.15) -> bool:
        """请求立即停止当前后台动作并等待收尾；超时未退出时拒绝重复 start。"""
        pending_fatal = None
        with self._lock:
            t = self._thread
            if self._error is not None and not isinstance(self._error, Exception):
                pending_fatal = self._error
                self._error = None
            running = self._running or (t is not None and t.is_alive())
            if not running and t is None:
                if pending_fatal is not None:
                    raise pending_fatal
                return False
            # 先推进 run_id，作废旧线程任何尚未回写的结果
            self._run_id += 1
            self._finished = False
        try:
            if motion is not None and hasattr(motion, "request_cancel"):
                motion.request_cancel()
            elif motion is not None and hasattr(motion, "stop"):
                motion.stop()
        except Exception:
            pass
        if t is not None and t is not threading.current_thread() and t.is_alive():
            t.join(timeout=max(0.01, float(timeout_s)))
        with self._lock:
            if self._error is not None and not isinstance(self._error, Exception):
                pending_fatal = self._error
                self._error = None
            # 仅当 _thread 仍指向 t 且 t 仍存活时才保持占用态；
            # 若 _worker() 的 finally 已清空 _thread=None（仅 OS 线程析构尾声 is_alive 短暂为 True），
            # 绝不把 _running 反向写死成 True 导致永久死锁！
            if self._thread is t and t is not None and t.is_alive():
                # P2-B1: 旧线程仍活着时严禁清空 _thread/_running，防止重复 start 并发抢键
                self._running = True
                if pending_fatal is not None:
                    raise pending_fatal
                return False
            self._running = False
            self._finished = False
            self._thread = None
        if pending_fatal is not None:
            raise pending_fatal
        return True


class PlatformPatrolFSM:
    """05 §2.2 八阶段平台巡逻；每次 tick 都从最新黄点/平台观测出发。"""

    ROPE_ACTIONS = {"CLIMB_UP", "CLIMB_DOWN", "JUMP_GRAB",
                    "JUMP_ROPE_LEFT", "JUMP_ROPE_RIGHT"}
    DROP_ACTIONS = {"DOWN_JUMP", "WALK_LEFT_DROP", "WALK_RIGHT_DROP",
                    "JUMP_LEFT_LONG_DROP", "JUMP_RIGHT_LONG_DROP"}

    def __init__(self, graph, motion, log=None, clock=time.monotonic,
                 verify_window: float = 0.30, verify_y_tol: float = 60.0,
                 dwell_sampler=None, get_explicit_target=None,
                 get_target_pids=None, get_blocked_pids=None,
                 dynamic_threshold: int = 0,
                 dynamic_retry_s: float = 600.0,
                 dwell_point_mode: str = DWELL_POINT_MODE_CENTER,
                 dwell_bias_forward=DWELL_BIAS_FORWARD_PX,
                 dwell_lookahead_gap=DWELL_LOOKAHEAD_GAP_PX,
                 dwell_danger_radius: float = DWELL_DANGER_RADIUS_PX,
                 dwell_repeat_shift: float = DWELL_REPEAT_SHIFT_PX,
                 dwell_stay_prob: float = DWELL_STAY_PROB,
                 roam_prob: float = 0.0,
                 roam_min_span_px: float = 120.0,
                 roam_frac_range=(0.35, 0.65),
                 interrupt_observe_s=INTERRUPT_OBSERVE_S,
                 dwell_rng=None, target_rng=None,
                 non_blocking: bool = False,
                 get_live_mobs=None,
                 respawn_cd_s: float = 7.5,
                 min_platform_width_px: float = 60.0,
                 get_prefer_most_mobs=None,
                 local_mob_wait_max_s: float = 2.5):
        self.graph = graph
        self.motion = motion
        self.non_blocking = bool(non_blocking)
        self._async_runner = AsyncMotionRunner() if self.non_blocking else None
        self._async_edge_ctx = None
        # 动态/不可信平台：移动平台在拓扑里是静态节点，反复失败后暂时移出
        # 目标池，到期自动重试（拓扑本身不变，只是巡路目标回避）。
        self.dynamic_threshold = max(0, int(dynamic_threshold))
        self.dynamic_retry_s = max(0.0, float(dynamic_retry_s))
        self.node_failures: dict = {}
        self.dynamic_nodes: set = set()
        self._dynamic_retry_at = 0.0
        # 宏观层动态收益比（刷怪冷却恢复 + 实时 YOLO 活怪数 + 历史空台衰减）
        self.get_live_mobs = get_live_mobs
        self.get_prefer_most_mobs = get_prefer_most_mobs or (lambda: False)
        try:
            self.local_mob_wait_max_s = max(0.3, float(local_mob_wait_max_s))
        except (TypeError, ValueError):
            self.local_mob_wait_max_s = 2.5
        # 视野怪多优先模式运行态（脚下先清超时/放行、锁定惯性、失败跳过冷却）
        self._local_mob_wait_since = None
        self._local_mob_wait_pid = None
        self._local_mob_hold_until = 0.0
        self._local_mob_bypass_pid = None
        self._local_mob_bypass_until = 0.0
        self._saved_target_from_live = False
        self._saved_target_mobs = 0
        self._mob_target_cooldown_until: dict = {}
        try:
            self.respawn_cd_s = max(1.0, float(respawn_cd_s))
        except (TypeError, ValueError):
            self.respawn_cd_s = 7.5
        try:
            self.min_platform_width_px = max(0.0, float(min_platform_width_px))
        except (TypeError, ValueError):
            self.min_platform_width_px = 60.0
        self.last_visit_at: dict = {}
        self.mob_ema: dict = {}
        self.obs_visits: dict = {}
        self.obs_empty_streak: dict = {}
        self._live_mobs: dict = {}       # pid -> (count, ts)
        self.total_visit_count: int = 0
        self.empty_visit_count: int = 0
        # 方案-1：跳抓需要查绳的 y 界（老拓扑缓存没有 rope_y_top/bot 字段时回退查 graph.ladders）。
        try:
            if getattr(motion, "graph", None) is None:
                motion.graph = graph
        except Exception:
            pass
        self.log = log or (lambda *_a: None)
        self._clock = clock
        self.verify_window = min(0.40, max(0.20, float(verify_window)))
        self.verify_y_tol = max(0.0, float(verify_y_tol))
        self.dwell_sampler = dwell_sampler or (lambda: 3.0)
        self._arrived_dwell = None       # ARRIVED 时采样的驻留时长，_position 复用它（不重复采样）
        # 驻留点拟人化（A+B）：默认 center 保持平台几何中心原行为；
        # arrival_bias 才启用到达偏置随机驻留 + 前瞻下一动作站位。
        _dwell_mode = str(dwell_point_mode or DWELL_POINT_MODE_CENTER).strip().lower()
        if _dwell_mode not in (DWELL_POINT_MODE_CENTER, DWELL_POINT_MODE_ARRIVAL_BIAS):
            _dwell_mode = DWELL_POINT_MODE_CENTER
        self.dwell_point_mode = _dwell_mode
        self.dwell_bias_forward = _dwell_range_pair(
            dwell_bias_forward, DWELL_BIAS_FORWARD_PX)
        self.dwell_lookahead_gap = _dwell_range_pair(
            dwell_lookahead_gap, DWELL_LOOKAHEAD_GAP_PX)
        try:
            self.dwell_danger_radius = max(0.0, float(dwell_danger_radius))
        except (TypeError, ValueError):
            self.dwell_danger_radius = DWELL_DANGER_RADIUS_PX
        try:
            self.dwell_repeat_shift = max(0.0, float(dwell_repeat_shift))
        except (TypeError, ValueError):
            self.dwell_repeat_shift = DWELL_REPEAT_SHIFT_PX
        try:
            self.dwell_stay_prob = min(1.0, max(0.0, float(dwell_stay_prob)))
        except (TypeError, ValueError):
            self.dwell_stay_prob = DWELL_STAY_PROB
        self.interrupt_observe_s = _dwell_range_pair(
            interrupt_observe_s, INTERRUPT_OBSERVE_S)
        self._dwell_rng = dwell_rng or random.uniform
        # 目标平台加权随机（#18）：与 dwell_rng 分开，避免消耗驻留点随机序列
        self._target_rng = target_rng or random.uniform
        try:
            self.roam_prob = min(1.0, max(0.0, float(roam_prob)))
        except (TypeError, ValueError):
            self.roam_prob = 0.0
        try:
            self.roam_min_span_px = max(40.0, float(roam_min_span_px))
        except (TypeError, ValueError):
            self.roam_min_span_px = 120.0
        self.roam_frac_range = _dwell_range_pair(roam_frac_range, (0.35, 0.65))
        self._roam_target_x = None       # 到台后偶尔顺路多走半段的目标 x
        self._last_roam_pid = None       # 上一次触发多走半段的平台（避免连续两次）
        self._dwell_last_x: dict = {}    # pid -> 上次驻留点 x（重复访问换位）
        self._arrive_dir = 0             # 最近一次 ARRIVED 的水平到达朝向（+1 右 / -1 左 / 0 未知）
        self.get_explicit_target = get_explicit_target or (lambda: None)
        # 巡路平台多选（宿主「巡路平台」下拉）：只把勾选平台当目标，路径可经过
        # 未勾选平台；getter 返回空/None = 全图。每轮 PLAN 现取，改勾选不用重启脚本。
        self.get_target_pids = get_target_pids or (lambda: None)
        # 拉黑平台（宿主「拉黑平台」下拉）：只从目标池排除，不当作巡路目标；
        # 拓扑不删、路径仍可路过（用户 2026-12-20 澄清语义）。
        self.get_blocked_pids = get_blocked_pids or (lambda: None)
        self._whitelist_warned = None
        self._whitelist_stay_logged = False
        self.phase = PatrolPhase.OBSERVE
        self.phase_at = self._clock()
        self.current_pid = None
        self.target_pid = None
        self.saved_target_pid = None     # 攻击中断时保存的原巡路目标平台
        self.saved_path = []             # 攻击中断时保存的原巡路边链（打完怪续走）
        self.edge = None
        self.pending = None
        self.observation = {}
        self.visited = set()
        self.failures = {}
        self.edge_block_until = {}
        self.dwell_until = 0.0
        self.recovery_reason = ""
        self.recovery_level = 0
        self.recovery_edge = None
        self.recover_immediate = False
        self.stall_origin = None
        # 29b/31a（2026-12-17）：攻击中断冷却 & 当前平台未知等待归属
        self._interrupt_hold_until = 0.0
        self._interrupt_until = 0.0
        self._no_reachable_until = 0.0  # 「无可达未访问平台」退避截止（2026-12-21）
        self._combat_since = None       # 2026-12-21：战斗接管开始时刻（VERIFY 暂停计时用）
        self._interrupt_count = {}     # 边 → 最近中断时间戳列表（时间窗拉黑判据）
        self._pid_wait_until = 0.0
        self._pid_wait_since = None
        self._pid_wait_logged = False   # 未知等待期只打一次阶段日志，快速重试轮次静默
        self.last_verify = {}
        self._arrived_count = 0
        self.log("[全图·阶段] %s · 黄点锁位/平台追踪启动" % PatrolPhase.OBSERVE.value)

    def note_live_mobs(self, counts_by_pid, now=None, replace: bool = True) -> None:
        """写入视野内 YOLO 映射到拓扑平台的实时活怪数（供宏观选台优先响应）。"""
        if not isinstance(counts_by_pid, dict):
            return
        t = float(self._clock() if now is None else now)
        if replace:
            self._live_mobs.clear()
        for k, v in counts_by_pid.items():
            try:
                pid = int(k)
                cnt = int(v)
            except (TypeError, ValueError):
                continue
            if cnt > 0:
                self._live_mobs[pid] = (cnt, t)
            else:
                self._live_mobs.pop(pid, None)

    def note_platform_mobs(self, pid: int, seen_count: int,
                           visited_complete: bool = False, now=None) -> None:
        """记录在平台 pid 实际观测到的怪物数，维护 EMA 与空台衰减统计。"""
        try:
            pid = int(pid)
            cnt = max(0, int(seen_count))
        except (TypeError, ValueError):
            return
        t = float(self._clock() if now is None else now)
        nd = self.graph.nodes.get(pid) if getattr(self.graph, "nodes", None) else None
        if getattr(self.graph, "has_life_data", False):
            prior = float(getattr(nd, "spawn_count", 0) or 0) if nd is not None else 0.0
        else:
            prior = 1.0
        prev = self.mob_ema.get(pid, prior)
        alpha = 0.35
        self.mob_ema[pid] = (1.0 - alpha) * float(prev) + alpha * float(cnt)
        if visited_complete:
            self.last_visit_at[pid] = t
            self.obs_visits[pid] = int(self.obs_visits.get(pid, 0)) + 1
            self.total_visit_count += 1
            if cnt <= 0:
                self.obs_empty_streak[pid] = int(self.obs_empty_streak.get(pid, 0)) + 1
                self.empty_visit_count += 1
            else:
                self.obs_empty_streak[pid] = 0

    def _query_live_mobs(self, now: float, ttl_s: float = 1.8) -> dict:
        """合并外部回调与内部记录的实时活怪数（超过 ttl_s 自动过期）。"""
        out = {}
        stale = []
        for pid, (cnt, ts) in self._live_mobs.items():
            if now - float(ts) <= ttl_s and cnt > 0:
                out[int(pid)] = int(cnt)
            else:
                stale.append(pid)
        for pid in stale:
            self._live_mobs.pop(pid, None)
        getter = self.get_live_mobs
        if callable(getter):
            try:
                ext = getter() or {}
                if isinstance(ext, dict):
                    for k, v in ext.items():
                        try:
                            pk, pv = int(k), int(v)
                        except (TypeError, ValueError):
                            continue
                        if pv > 0:
                            out[pk] = max(out.get(pk, 0), pv)
            except Exception:
                pass
        return out

    def _cur_world_x(self):
        obs = self.observation or {}
        pos = obs.get("snapped_pos") or obs.get("world_pos")
        if pos and len(pos) >= 1:
            try:
                v = float(pos[0])
                if math.isfinite(v):
                    return v
            except (TypeError, ValueError):
                pass
        return None

    def _find_path_pos(self, src_pid: int, dst_pid: int):
        """位置感知寻路包装（对不接受 start_x 的测试桩图自动降级）。"""
        cur_x = self._cur_world_x()
        if cur_x is not None and hasattr(self.graph, "shortest_paths_from"):
            try:
                return self.graph.find_path(
                    src_pid, dst_pid, edge_penalty_fn=self._penalty, start_x=cur_x)
            except TypeError:
                pass
        return self.graph.find_path(src_pid, dst_pid, edge_penalty_fn=self._penalty)

    def _set_phase(self, phase: PatrolPhase, detail: str = "") -> None:
        # 同阶段同详情重复进入时不重复打日志（如等待归属期的逐帧翻转）
        _repeat = (self.phase == phase
                   and detail == getattr(self, "_phase_detail", ""))
        self.phase = phase
        self.phase_at = self._clock()
        self._phase_detail = detail
        if _repeat:
            return
        suffix = (" · " + detail) if detail else ""
        self.log("[全图·阶段] %s%s" % (phase.value, suffix))

    def _looks_on_rope(self) -> bool:
        """宽松判定「角色大概挂在绳上」（2026-12-20）。

        宿主 locator["on_rope"] 的 x 容差只有 10 世界px（小于 16px 量化的读数误差）：
        实测挂绳时 world=(665,821)、绳轴 687 差 22px → on_rope=False，FSM 掉进
        「黄点已定位但当前平台未知，等待归属」→ 三级恢复 PNone 空转。这里按同一
        口径用 ROPE_SNAP_X_TOL 兜底，snapped_pos / world_pos 任一命中即算在绳上。
        """
        obs = self.observation or {}
        _vis = obs.get("visual_on_rope")
        if _vis is False:
            return False
        if _vis is True:
            return True
        pos = obs.get("snapped_pos") or obs.get("world_pos")
        if not pos or len(pos) < 2:
            return False
        try:
            x = float(pos[0])
            foot_y = float(pos[1]) + 45.0      # 黄点是身体中心，脚底 = y + 45
        except (TypeError, ValueError):
            return False
        for ld in getattr(self.graph, "ladders", None) or []:
            try:
                lx = float(ld.x)
                y1 = float(ld.y1)
                y2 = float(ld.y2)
            except (AttributeError, TypeError, ValueError):
                continue
            if abs(x - lx) <= ROPE_SNAP_X_TOL and y1 - 4.0 <= foot_y <= y2 + 4.0:
                return True
        return False

    def _rope_climb_out(self) -> None:
        """绳上停滞脱困：从吸附 x 找匹配梯绳并爬到绳顶，让归属自然恢复。"""
        snapped = (self.observation.get("snapped_pos")
                   or self.observation.get("world_pos"))
        if not snapped:
            return
        try:
            sx = float(snapped[0])
        except (TypeError, ValueError, IndexError):
            return
        ladder = None
        for ld in getattr(self.graph, "ladders", None) or []:
            if abs(float(getattr(ld, "x", -1e9)) - sx) <= ROPE_SNAP_X_TOL:
                ladder = ld
                break
        if ladder is None:
            self.log("· [全图·脱困] 绳上停滞但找不到匹配梯绳（x=%.1f），继续等待" % sx)
            return
        self.log("· [全图·脱困] 绳上停滞 %.0fs，主动爬到绳顶 L%d" % (
            ROPE_STUCK_S, int(getattr(ladder, "id", -1))))
        try:
            self.motion.climb_ladder(float(ladder.x), up=True)
        except Exception as exc:
            self.log("· [全图·脱困] 爬顶失败（忽略，下轮重试）：%s" % exc)

    @staticmethod
    def _key(edge):
        # P2-H9: 带入锚点标识（梯绳/目标绳/传送门/16px 量化起跳点），
        # 避免同对平台间并排多根绳梯或传送门因其中一根失败被连坐拉黑。
        lid = getattr(edge, "ladder_id", None)
        tlid = getattr(edge, "target_ladder_id", None)
        pname = getattr(edge, "portal_name", None)
        if lid is not None:
            anchor = ("L", int(lid))
        elif tlid is not None:
            anchor = ("TL", int(tlid))
        elif pname:
            anchor = ("P", str(pname))
        else:
            tx = getattr(edge, "takeoff_x", None)
            if tx is None:
                tx = getattr(edge, "trigger_x", None)
            anchor = ("X", int(math.floor(float(tx or 0.0) / 16.0 + 0.5)))
        return (int(edge.from_id), int(edge.to_id), str(edge.action), anchor)

    def _penalty(self, edge):
        key = self._key(edge)
        blocked = self.edge_block_until.get(key)
        if blocked is not None:
            if self._clock() < blocked:
                return 1e6
            self.edge_block_until.pop(key, None)
        return 50.0 * int(self.failures.get(key, 0))

    def _priority_interrupt_active(self) -> bool:
        """29b：查询 motion 的攻击优先中断条件当前是否仍成立。"""
        checker = getattr(self.motion, "priority_interrupt_checker", None)
        if checker is None:
            return False
        try:
            return bool(checker())
        except Exception:
            return False

    def _observe(self, observation) -> None:
        self.observation = dict(observation or {})
        pid = self.observation.get("platform_id")
        try:
            self.current_pid = int(pid) if pid is not None else None
        except (TypeError, ValueError):
            self.current_pid = None

    def _target_pool(self):
        """勾选巡路平台 → 允许作为目标的 pid 集合；None/空 = 全图。"""
        getter = self.get_target_pids
        if getter is None:
            return None
        try:
            raw = getter()
        except Exception:
            return None
        if not raw:
            return None
        out = set()
        for value in raw:
            try:
                out.add(int(value))
            except (TypeError, ValueError):
                continue
        return out or None

    def _blocked_pids(self) -> set:
        """拉黑平台：只排除出目标池（永久，直到取消勾选），路径仍可路过。"""
        getter = self.get_blocked_pids
        if getter is None:
            return set()
        try:
            raw = getter() or ()
        except Exception:
            return set()
        out = set()
        for value in raw:
            try:
                out.add(int(value))
            except (TypeError, ValueError):
                continue
        return out

    def _best_target(self, pid, candidates):
        """宏观选台：单源位置感知 Dijkstra + 动态收益比打分 + 优质候选加权随机。

        Score = (预期怪数 × 刷怪冷却恢复系数) / (移动耗时秒数 + 预估清怪耗时)
        - 预期怪数：优先取视野内实时 YOLO 活怪数；其次融合静态刷怪点 spawn_count 与历史 EMA。
        - 刷怪冷却：按单平台 last_visit_at 恢复（不因 visited 清零而回头刷刚清完的空台）。
        - 前 3 名内剔除显著劣质候选（score < 55% 最优分），剩余按 3/2/1 权重随机，
          兼顾最优效率与 #18 路线自然变化。
        """
        cand_list = []
        seen_c = set()
        for c in candidates:
            try:
                ci = int(c)
            except (TypeError, ValueError):
                continue
            if ci != int(pid) and ci not in seen_c:
                seen_c.add(ci)
                cand_list.append(ci)
        if not cand_list:
            return None

        now = float(self._clock())
        cur_x = self._cur_world_x()
        live_mobs = self._query_live_mobs(now)
        has_life = bool(getattr(self.graph, "has_life_data", False))

        sp_map = None
        if hasattr(self.graph, "shortest_paths_from"):
            try:
                sp_map = self.graph.shortest_paths_from(
                    int(pid), start_x=cur_x, edge_penalty_fn=self._penalty)
            except Exception:
                sp_map = None

        ranked = []
        for candidate in cand_list:
            if sp_map is not None:
                hit = sp_map.get(candidate)
                if not hit or not hit[2]:
                    continue
                travel_s = float(hit[0])
                path = list(hit[2])
            else:
                path = self.graph.find_path(pid, candidate, edge_penalty_fn=self._penalty)
                if not path:
                    continue
                travel_s = 0.0
                for e in path:
                    travel_s += float(getattr(e, "cost", 0.0))
                    try:
                        pen = float(self._penalty(e) or 0.0)
                    except Exception:
                        pen = 0.0
                    if math.isfinite(pen) and pen > 0.0:
                        travel_s += pen

            nd = self.graph.nodes.get(candidate)
            live = int(live_mobs.get(candidate, 0))
            spawn_cnt = int(getattr(nd, "spawn_count", 0) or 0) if nd is not None else 0
            if candidate in self.mob_ema:
                ema = float(self.mob_ema[candidate])
                if has_life and spawn_cnt > 0:
                    base_mobs = max(0.05, 0.6 * float(spawn_cnt) + 0.4 * ema)
                else:
                    base_mobs = max(0.05, ema)
            elif has_life:
                base_mobs = float(spawn_cnt) if spawn_cnt > 0 else 0.05
            else:
                base_mobs = 0.05 if int(self.obs_empty_streak.get(candidate, 0)) >= 3 else 1.0

            last_t = self.last_visit_at.get(candidate)
            if last_t is None:
                cd_factor = 1.0
            else:
                cd_s = float(getattr(nd, "respawn_s", 0.0) or 0.0) if nd is not None else 0.0
                if cd_s <= 0.0:
                    cd_s = self.respawn_cd_s
                if not has_life and int(self.obs_empty_streak.get(candidate, 0)) >= 3:
                    cd_s = max(cd_s, 120.0)
                elapsed = max(0.0, now - float(last_t))
                cd_factor = min(1.0, max(0.05, elapsed / max(1.0, cd_s)))

            expected = max(float(live), base_mobs * cd_factor)
            clear_s = 1.2 + 0.55 * expected
            score = expected / max(0.25, travel_s + clear_s)
            metric = (-round(score, 6), round(travel_s * 100), candidate)
            ranked.append((metric, candidate, path, score))

        if not ranked:
            return None
        ranked.sort(key=lambda item: item[0])
        best_score = ranked[0][3]
        top = [ranked[0]]
        for item in ranked[1:3]:
            if best_score > 0.0 and item[3] >= 0.55 * best_score:
                top.append(item)
        if len(top) == 1:
            m, cid, p, _s = top[0]
            return (m, cid, p)
        weights = (3.0, 2.0, 1.0)[:len(top)]
        total = sum(weights)
        try:
            u = float(self._target_rng(0.0, total))
        except Exception:
            u = 0.0
        acc = 0.0
        for item, w in zip(top, weights):
            acc += w
            if u <= acc:
                return (item[0], item[1], item[2])
        last = top[-1]
        return (last[0], last[1], last[2])

    def _prefer_most_mobs_enabled(self) -> bool:
        """读取「视野怪多优先」热开关；默认 False 保持原全图巡路打分。"""
        getter = getattr(self, "get_prefer_most_mobs", None)
        if callable(getter):
            try:
                return bool(getter())
            except Exception:
                return False
        return False

    def _best_target_most_mobs(self, pid, candidates, live_mobs: dict, now: float):
        """视野怪多优先选台：按 YOLO 实时活怪数降序直选，并列取路径耗时最短。

        失败跳过护栏：自动跳过处于失败冷却或最短路径含拉黑/高罚边的平台。
        返回 (metric, candidate_pid, path, live_count) 或 None。
        """
        if not live_mobs:
            return None
        cand_list = []
        seen_c = set()
        for c in candidates:
            try:
                ci = int(c)
            except (TypeError, ValueError):
                continue
            if ci == int(pid) or ci in seen_c:
                continue
            seen_c.add(ci)
            if int(live_mobs.get(ci, 0)) <= 0:
                continue
            cd_until = float(self._mob_target_cooldown_until.get(ci, 0.0) or 0.0)
            if now < cd_until:
                continue
            if cd_until > 0.0:
                self._mob_target_cooldown_until.pop(ci, None)
            cand_list.append(ci)
        if not cand_list:
            return None

        cur_x = self._cur_world_x()
        sp_map = None
        if hasattr(self.graph, "shortest_paths_from"):
            try:
                sp_map = self.graph.shortest_paths_from(
                    int(pid), start_x=cur_x, edge_penalty_fn=self._penalty)
            except Exception:
                sp_map = None

        ranked = []
        for candidate in cand_list:
            if sp_map is not None:
                hit = sp_map.get(candidate)
                if not hit or not hit[2]:
                    continue
                travel_s = float(hit[0])
                path = list(hit[2])
            else:
                path = self.graph.find_path(pid, candidate, edge_penalty_fn=self._penalty)
                if not path:
                    continue
                travel_s = 0.0
                for e in path:
                    travel_s += float(getattr(e, "cost", 0.0))
            # 失败跳过护栏：路径经过高罚/拉黑边或动态平台时不强冲
            if any(int(e.to_id) in self.dynamic_nodes or self._penalty(e) >= 100.0 for e in path):
                continue
            live = int(live_mobs.get(candidate, 0))
            metric = (-live, round(travel_s * 100), candidate)
            ranked.append((metric, candidate, path, live))
        if not ranked:
            return None
        ranked.sort(key=lambda item: item[0])
        return ranked[0]

    def _prune_dynamic_nodes(self) -> None:
        """动态平台黑名单到期重试：到期后重新加入目标池，下次失败会再被标记。"""
        if self.dynamic_nodes and self._clock() >= self._dynamic_retry_at:
            self.log("· [全图·巡路] 动态平台黑名单到期，%s 重新加入目标池"
                     % ",".join("P%d" % p for p in sorted(self.dynamic_nodes)))
            self.dynamic_nodes.clear()

    def _plan(self) -> None:
        self._prune_dynamic_nodes()
        pid = self.current_pid
        if pid is None or pid not in self.graph.nodes:
            # 31a（2026-12-17）+ 绳上分流（2026-12-19）：平台归属不上有两种情况——
            # ① 黄点落在平台缝/归属未稳：等 PID_UNKNOWN_WAIT_S 重观察，连等
            #    PID_UNKNOWN_RECOVER_S 仍未知才走恢复；
            # ② 角色挂在绳上（on_rope）：绳中段本来就不属于任何平台，属正常态，
            #    不推恢复等级；连续 ROPE_STUCK_S 仍绳上才主动爬到绳顶脱困。
            now = self._clock()
            if bool(self.observation.get("on_rope")) or self._looks_on_rope():
                self._pid_wait_since = None
                self._pid_wait_logged = False
                self._pid_wait_until = now + PID_UNKNOWN_WAIT_S
                # 挂绳等待期间清空地面停滞基准，防止 3.5s 地面停滞抢占 5.0s 绳上脱困
                self.stall_origin = None
                if not getattr(self, "_rope_hold_logged", False):
                    self._rope_hold_logged = True
                    self.log("[全图·阶段] 黄点在绳上（平台未知为正常态），"
                             "等待爬顶/落地后归属恢复")
                _rs = getattr(self, "_rope_stuck_since", None)
                if _rs is None:
                    self._rope_stuck_since = now
                elif now - float(_rs) >= ROPE_STUCK_S:
                    if self.is_executing_async():
                        self.phase = PatrolPhase.OBSERVE
                        return
                    if hasattr(self.motion, "clear_cancel"):
                        self.motion.clear_cancel()
                    self._rope_stuck_since = now
                    if int(getattr(self, "_rope_escape_tries", 0)) < 1:
                        self._rope_escape_tries = 1
                        # 用户 2026-12-20 实测：挂在绳上可用「方向键+跳」离绳
                        self.log("· [全图·脱困] 绳上停滞 %.0fs，先用「方向键+跳」脱困"
                                 % ROPE_STUCK_S)
                        try:
                            self.motion.micro_unstuck(force_combo=True)
                        except TypeError:
                            self.motion.micro_unstuck()
                    else:
                        self._rope_escape_tries = 0
                        self._rope_climb_out()
                self.phase = PatrolPhase.OBSERVE
                return
            self._rope_stuck_since = None
            self._rope_hold_logged = False
            self._rope_escape_tries = 0
            if self._pid_wait_since is None:
                self._pid_wait_since = now
            if now - float(self._pid_wait_since) < PID_UNKNOWN_RECOVER_S - 1e-9:
                self._pid_wait_until = now + PID_UNKNOWN_WAIT_S
                if not self._pid_wait_logged:
                    self._pid_wait_logged = True
                    self._set_phase(PatrolPhase.OBSERVE,
                                    "黄点已定位但当前平台未知，等待归属")
                else:
                    # 快速重试轮次静默切回 OBSERVE：只更新阶段状态，不重复打日志
                    self.phase = PatrolPhase.OBSERVE
                    self.phase_at = now
                    self._phase_detail = "黄点已定位但当前平台未知，等待归属"
                return
            self._pid_wait_since = None
            self._pid_wait_logged = False
            self._enter_recover("黄点已定位但当前平台未知", count_edge=False)
            return
        self._pid_wait_since = None
        self._pid_wait_logged = False
        self._rope_escape_tries = 0
        now = float(self._clock())
        self.visited.add(pid)
        self.last_visit_at[pid] = now
        explicit = self.get_explicit_target()
        try:
            explicit = int(explicit) if explicit is not None else None
        except (TypeError, ValueError):
            explicit = None
        if explicit is not None and explicit in self._blocked_pids():
            explicit = None          # 被拉黑平台不作为目标（路过仍可）
        if explicit is not None:
            self.target_pid = explicit
            if explicit == pid:
                self.saved_target_pid = None
                self.saved_path = []
                self._set_phase(PatrolPhase.ARRIVED, "已到显式目标 P%d" % pid)
                return
            path = self._find_path_pos(pid, explicit)
            if not path:
                self._enter_recover("无路径 P%d→P%d" % (pid, explicit), count_edge=False)
                return
            self.saved_target_pid = explicit
            self.saved_path = list(path)
        else:
            allowed = self._target_pool()
            live_mobs = self._query_live_mobs(now)
            pool = [int(p) for p in self.graph.nodes
                    if allowed is None or int(p) in allowed]
            # 动态/不可信平台暂时移出目标池（显式目标不受此限制）
            if self.dynamic_nodes:
                pool = [p for p in pool if p not in self.dynamic_nodes]
            # 拉黑平台：只从目标池排除（不作为巡路目标），拓扑不删、路径仍可路过
            _blocked = self._blocked_pids()
            if _blocked:
                pool = [p for p in pool if p not in _blocked]
            # 自动过滤无怪/死胡同（零出边）/过窄平台（仅未设手动白名单时生效，路径仍可借道）
            if allowed is None and pool:
                if getattr(self.graph, "has_life_data", False):
                    spawn_pool = [
                        p for p in pool
                        if int(getattr(self.graph.nodes[p], "spawn_count", 0) or 0) > 0
                        or live_mobs.get(p, 0) > 0
                    ]
                    if spawn_pool:
                        pool = spawn_pool
                if hasattr(self.graph, "get_outgoing_edges"):
                    non_dead = [p for p in pool if self.graph.get_outgoing_edges(p)]
                    if non_dead:
                        pool = non_dead
                if (not getattr(self.graph, "has_life_data", False)
                        and self.min_platform_width_px > 0.0):
                    wide_pool = []
                    for p in pool:
                        nd = self.graph.nodes.get(p)
                        w = (float(nd.x_max) - float(nd.x_min)) if nd is not None else 0.0
                        if w >= self.min_platform_width_px or live_mobs.get(p, 0) > 0:
                            wide_pool.append(p)
                    if wide_pool:
                        pool = wide_pool
            prefer_most = self._prefer_most_mobs_enabled()
            if prefer_most:
                # ① 脚下有怪先清（只看 YOLO 视野内当前平台活怪；跳过拉黑/动态平台）
                local_mobs = (int(live_mobs.get(pid, 0))
                              if (pid not in _blocked and pid not in self.dynamic_nodes)
                              else 0)
                if local_mobs > 0:
                    _bypass_ok = (self._local_mob_bypass_pid == pid
                                  and now < float(self._local_mob_bypass_until or 0.0))
                    if not _bypass_ok:
                        if (self._local_mob_wait_since is None
                                or self._local_mob_wait_pid != pid):
                            self._local_mob_wait_since = now
                            self._local_mob_wait_pid = pid
                        waited = now - float(self._local_mob_wait_since)
                        if waited < self.local_mob_wait_max_s:
                            self.stall_origin = None
                            self._local_mob_hold_until = now + 0.15
                            self._set_phase(
                                PatrolPhase.OBSERVE,
                                "视野怪多优先：P%d 脚下有怪，先清怪再移动" % pid)
                            return
                        self._local_mob_bypass_pid = pid
                        self._local_mob_bypass_until = now + 3.5
                        self._local_mob_wait_since = None
                        self.log("· [全图·巡路] 视野怪多优先：P%d 脚下怪等待 %.1fs 未清完，临时放行巡路" % (pid, waited))
                else:
                    self._local_mob_wait_since = None
                    self._local_mob_wait_pid = None
            else:
                self._local_mob_wait_since = None
                self._local_mob_wait_pid = None
                self._local_mob_hold_until = 0.0
            # 优先续走攻击中断前保存的原巡路路径（打完怪按原路径继续巡路）
            resumed_path = None
            _saved_t = self.saved_target_pid
            _saved_cd = (prefer_most and _saved_t is not None
                         and now < float(self._mob_target_cooldown_until.get(int(_saved_t), 0.0) or 0.0))
            if (_saved_t is not None and int(_saved_t) != pid and not _saved_cd
                    and int(_saved_t) in pool and int(_saved_t) not in self.visited):
                # 1) 仍在原路径某个节点上 → 校验剩余边未拉黑/未超罚/无动态平台后再切出续走
                for _idx, _e in enumerate(self.saved_path or ()):
                    if int(_e.from_id) == pid and int(_e.to_id) in self.graph.nodes:
                        _cand = list(self.saved_path[_idx:])
                        if (_cand and int(_cand[-1].to_id) == int(_saved_t)
                                and all(int(e.to_id) in self.graph.nodes
                                        and int(e.to_id) not in self.dynamic_nodes
                                        and self._penalty(e) < 100.0
                                        for e in _cand)):
                            resumed_path = _cand
                            break
                # 2) 战斗中被打落到路径外 → 仍朝原目标就近重规划
                if not resumed_path:
                    _replan = self._find_path_pos(pid, int(_saved_t))
                    if _replan and (not prefer_most or all(
                            int(e.to_id) not in self.dynamic_nodes
                            and self._penalty(e) < 100.0 for e in _replan)):
                        resumed_path = _replan
            if resumed_path and prefer_most and live_mobs:
                # 锁定惯性护栏：
                # - 原目标是全图兜底(0怪)而视野新出现活怪 → 立刻改去怪最多的活怪台；
                # - 原目标是活怪锁定 → 保持惯性不因小幅波动/滑出视野折返，仅当其他可达台
                #   活怪数明显反超（>= 原锁定怪数 + 2）才换台。
                _live_chk = self._best_target_most_mobs(pid, pool, live_mobs, now)
                if not self._saved_target_from_live:
                    if _live_chk is not None and int(_live_chk[1]) != int(_saved_t):
                        resumed_path = None
                else:
                    _cur_saved_live = int(live_mobs.get(int(_saved_t), 0))
                    if _cur_saved_live > 0:
                        self._saved_target_mobs = _cur_saved_live
                    _ref_mobs = max(int(self._saved_target_mobs), _cur_saved_live)
                    if (_live_chk is not None and int(_live_chk[1]) != int(_saved_t)
                            and int(_live_chk[3]) >= _ref_mobs + 2):
                        resumed_path = None
            # ② 视野内怪最多优先（忽略 visited，只受目标池/拉黑/失败冷却约束）
            _live_pick = (self._best_target_most_mobs(pid, pool, live_mobs, now)
                          if (not resumed_path and prefer_most and live_mobs) else None)
            if resumed_path:
                self.target_pid = int(_saved_t)
                path = list(resumed_path)
                self.saved_path = list(path)
            elif _live_pick is not None:
                _lmetric, _lcid, _lpath, _lcnt = _live_pick
                self._whitelist_stay_logged = False
                self.target_pid = int(_lcid)
                path = list(_lpath)
                self.visited.discard(int(self.target_pid))
                self.saved_target_pid = int(self.target_pid)
                self.saved_path = list(path)
                self._saved_target_from_live = True
                self._saved_target_mobs = int(_lcnt)
                self.log("· [全图·巡路] 视野怪多优先：直奔 P%d（实时活怪×%d）" % (int(_lcid), int(_lcnt)))
            else:
                self.saved_target_pid = None
                self.saved_path = []
                self._saved_target_from_live = False
                self._saved_target_mobs = 0
                candidates = [p for p in pool if p not in self.visited]
                if live_mobs:
                    cand_set = set(candidates)
                    for p in pool:
                        if (p != pid and p not in cand_set
                                and live_mobs.get(p, 0) > 0
                                and (now - float(self.last_visit_at.get(p, -1e9))) >= 2.5):
                            candidates.append(p)
                            cand_set.add(p)
                if candidates:
                    self._whitelist_stay_logged = False
                if not candidates:
                    if ((len(pool) == 1 and pid in pool)
                            or (allowed is not None and not pool)):
                        # 仅剩当前这一台（勾选单台或全图仅此一台刷怪）且当前就在该台上：原地驻留 3s 后复检
                        self.dwell_until = self._clock() + 3.0
                        if not self._whitelist_stay_logged:
                            self._whitelist_stay_logged = True
                            _stay_msg = (
                                "勾选平台仅 %d 个，原地驻留 3s" % len(pool)
                                if allowed is not None
                                else "刷怪目标平台仅当前 P%d，原地驻留 3s" % pid
                            )
                            self._set_phase(PatrolPhase.DWELLING, _stay_msg)
                        else:
                            self.phase = PatrolPhase.DWELLING
                            self.phase_at = self._clock()
                        return
                    self.visited.clear()
                    self.visited.add(pid)
                    candidates = [p for p in pool if p != pid]
                    self.log("[全图·巡路] %s遍历完成，重新开始"
                             % ("勾选平台" if allowed is not None else "全图"))
                pick = self._best_target(pid, candidates)
                if pick is None and len(self.visited) > 1:
                    # 剩余未访问平台均不可达（例如地图里存在孤立/无入边平台）：
                    # 说明本圈所有可达平台已遍历完毕，立刻清空 visited 开启新一圈巡路，
                    # 避免 candidates 非空导致永远进不了重置分支而卡死在 OBSERVE。
                    unreach = ",".join("P%d" % p for p in sorted(candidates)[:6])
                    self.visited.clear()
                    self.visited.add(pid)
                    candidates = [p for p in pool if p != pid]
                    self.log("[全图·巡路] 剩余未访问平台不可达（%s），开启新一圈遍历"
                             % (unreach or "-"))
                    pick = self._best_target(pid, candidates) if candidates else None
                if pick is None and allowed is not None:
                    # 勾选平台全部不可达（被墙/断连）：告警一次，临时退回全图巡路
                    signature = tuple(sorted(allowed))
                    if self._whitelist_warned != signature:
                        self._whitelist_warned = signature
                        self.log("⚠️ [全图·巡路] 勾选平台均不可达（%s），临时退回全图巡路"
                                 % ",".join("P%d" % p for p in signature))
                    candidates = [int(p) for p in self.graph.nodes
                                  if int(p) != pid and int(p) not in self.visited
                                  and int(p) not in self.dynamic_nodes
                                  and int(p) not in _blocked]
                    pick = self._best_target(pid, candidates) if candidates else None
                    if pick is None:
                        candidates = [int(p) for p in self.graph.nodes
                                      if int(p) != pid
                                      and int(p) not in self.dynamic_nodes
                                      and int(p) not in _blocked]
                        pick = self._best_target(pid, candidates) if candidates else None
                if pick is None:
                    # 2026-12-21：不再直接进 RECOVER 三级空转。无可达目标时原地退避
                    # NO_REACHABLE_BACKOFF_S 秒再重选并重置恢复等级（退避期内 OBSERVE
                    # 不再进 PLAN）；同时清掉停滞基准，避免退避等待被误判「位移停滞」。
                    self.recovery_level = 0
                    self.recovery_edge = None
                    self._level3_zero_drops = 0
                    self.stall_origin = None
                    _backoff = max(0.5, float(NO_REACHABLE_BACKOFF_S))
                    self._no_reachable_until = self._clock() + _backoff
                    self._set_phase(PatrolPhase.OBSERVE,
                                    "无可达未访问平台，%.1fs 后重选" % _backoff)
                    return
                _metric, self.target_pid, path = pick
                self.visited.discard(int(self.target_pid))
                self.saved_target_pid = int(self.target_pid)
                self.saved_path = list(path)
        self.path = list(path)
        self.edge = path[0]
        # 恢复等级只跟同一条边的连续失败挂钩：换到另一条边时等级归零，
        # 不再把上一轮的等级带到新边（之前到 3 级后锁死，换边后第一次失败也直接三级）。
        if (self.recovery_edge is None
                or self._key(self.edge) != self._key(self.recovery_edge)):
            self.recovery_level = 0
        self.pending = None
        self._set_phase(PatrolPhase.PLAN,
                        "P%d→P%d，首边 %s→P%d" % (
                            pid, self.target_pid, self.edge.action, self.edge.to_id))

    def is_executing_async(self) -> bool:
        """非阻塞模式下后台动作线程是否仍在执行。"""
        return bool(self._async_runner is not None and self._async_runner.is_running())

    def cancel_async(self, timeout_s: float = 0.15) -> bool:
        """取消正在后台运行的非阻塞动作，并把状态安全回退到 OBSERVE（保留原路径）。"""
        if self._async_runner is None:
            return False
        canceled = self._async_runner.cancel(self.motion, timeout_s=timeout_s)
        self._async_edge_ctx = None
        self._async_pos_ctx = None
        # P2-B1: 无论旧线程是否在 timeout_s 内退出，_run_id 已推进作废旧任务；
        # 统一退回 OBSERVE，待旧线程结束后按最新位置重规划，避免保留旧 self.edge 盲发动作。
        if self.phase in (PatrolPhase.EXECUTE, PatrolPhase.POSITIONING):
            self.pending = None
            self.edge = None
            self.stall_origin = None
            self._set_phase(PatrolPhase.OBSERVE, "取消后台非阻塞动作，保留路径待续")
        # 仅当确认后台线程已彻底退出（含先前超时后自然退出）时复位取消标志，
        # 防止后续战斗走位/安全位回位/跳抓测试被残留取消态截断；旧线程仍活时严禁清除。
        if not self.is_executing_async() and hasattr(self.motion, "clear_cancel"):
            self.motion.clear_cancel()
        return canceled

    def _finish_execute(self, edge, pid, ok: bool) -> None:
        if getattr(self.motion, "last_walk_priority_interrupted", False):
            # 攻击优先中断是正常让行：保存原巡路路径（saved_target_pid / saved_path）不丢弃，
            # 绝不拉黑拓扑边、不计边失败、不计地面停滞；打完怪后沿原路径续走。
            self.pending = None
            self.edge = None
            self.stall_origin = None
            now = self._clock()
            self._interrupt_hold_until = now + self._interrupt_observe_sampled()
            self._interrupt_until = now + INTERRUPT_WAIT_MAX_S
            self._set_phase(PatrolPhase.OBSERVE, "攻击优先中断，保存原路径并让行")
            return
        evidence = dict(getattr(self.motion, "last_execution", {}) or {})
        evidence.setdefault("ok", bool(ok))
        self.pending = {
            "edge": edge, "from": pid, "to": int(edge.to_id),
            "key": self._key(edge), "execute_ok": bool(ok),
            "evidence": evidence, "verify_started": self._clock(),
        }
        self._set_phase(PatrolPhase.VERIFY,
                        "窗口 %.2fs · execute_ok=%d" % (self.verify_window, bool(ok)))

    def _execute(self) -> None:
        if self._async_runner is not None:
            if self._async_runner.is_running():
                return
            if self._async_edge_ctx is not None:
                finished, ok, _err = self._async_runner.poll()
                if not finished:
                    return
                edge, pid = self._async_edge_ctx
                self._async_edge_ctx = None
                if _err is not None:
                    if not isinstance(_err, Exception):
                        raise _err
                    self.log("⚠️ [巡路·异步] 动作执行异常：%s: %s"
                             % (type(_err).__name__, _err))
                self._finish_execute(edge, pid, bool(ok))
                return
        edge = self.edge
        pid = self.current_pid
        if edge is None or pid is None:
            self._enter_recover("EXECUTE 缺少动作边或起点", count_edge=False)
            return
        from_node = self.graph.nodes.get(pid)
        to_node = self.graph.nodes.get(edge.to_id)
        from_bounds = ((from_node.x_min, from_node.x_max) if from_node else None)
        to_bounds = ((to_node.x_min, to_node.x_max) if to_node else None)
        self._set_phase(PatrolPhase.EXECUTE,
                        "P%d → %s → P%d" % (pid, edge.action, edge.to_id))
        if hasattr(self.motion, "clear_cancel"):
            self.motion.clear_cancel()
        if self._async_runner is not None:
            self._async_edge_ctx = (edge, pid)
            from_y = from_node.y if from_node else None
            self._async_runner.start(
                lambda: self.motion.execute_edge(
                    edge, from_bounds=from_bounds, to_bounds=to_bounds,
                    from_y=from_y))
            return
        ok = self.motion.execute_edge(
            edge, from_bounds=from_bounds, to_bounds=to_bounds,
            from_y=(from_node.y if from_node else None))
        self._finish_execute(edge, pid, bool(ok))

    def _verify_action(self) -> tuple:
        pending = self.pending or {}
        edge = pending.get("edge")
        ev = pending.get("evidence") or {}
        obs = self.observation
        if edge is None or not pending.get("execute_ok") or not ev.get("ok"):
            return False, False, False, "执行器返回失败"
        pid_ok = self.current_pid == int(edge.to_id)
        pos = obs.get("world_pos") or obs.get("snapped_pos")
        action = str(edge.action)
        expected_y = (float(edge.target_y) - 45.0
                      if getattr(edge, "target_y", None) is not None else None)
        if action in self.ROPE_ACTIONS:
            # BUG-11：JUMP_GRAB 的 target_y 是"抓绳高度 grab_y"（P25→P19 为 322.4），
            # 不是目标平台面；按它 -45 判 y 会把爬顶成功判成 y=bad（实测 9 次）。
            # 绳类动作一律用目标节点面 y 判，与 CLIMB_UP 的口径对齐。
            node = self.graph.nodes.get(int(edge.to_id))
            if node is not None:
                expected_y = float(node.y) - 45.0
        y_ok = bool(pos and expected_y is not None
                    and abs(float(pos[1]) - expected_y) <= self.verify_y_tol)
        if expected_y is None:
            y_ok = pid_ok
        dy = abs(float(ev.get("dy", 0.0) or 0.0))
        dx = abs(float(ev.get("dx", 0.0) or 0.0))
        if action in self.DROP_ACTIONS:
            action_ok = bool(ev.get("drop_seen") or ev.get("landing_seen") or dy >= 3.0)
        elif action in self.ROPE_ACTIONS:
            action_ok = bool(ev.get("rope_seen") or obs.get("on_rope") or dy >= 8.0)
        elif action.startswith("JUMP_"):
            action_ok = bool(ev.get("landing_seen") or dx >= 3.0 or dy >= 3.0)
        elif action == "PORTAL":
            action_ok = bool(ev.get("landing_seen") or pid_ok)
        else:
            action_ok = True
        detail = "pid=%d/%d y=%s evidence=%s" % (
            self.current_pid if self.current_pid is not None else -1,
            int(edge.to_id), "ok" if y_ok else "bad",
            ",".join(k for k in ("landing_seen", "drop_seen", "rope_seen") if ev.get(k)) or "none")
        return pid_ok, y_ok, action_ok, detail

    def _is_seam_walk_neighbor(self, target_pid: int, actual_pid: int,
                               ref_x: Optional[float] = None,
                               max_dx: float = 24.0) -> bool:
        """判断 actual_pid 是否与 target_pid 在连续平台接缝处以 WALK_LEFT/RIGHT 直接相连。"""
        edges = getattr(self.graph, "edges", None) or []
        for e in edges:
            act = str(getattr(e, "action", ""))
            if act not in ("WALK_LEFT", "WALK_RIGHT"):
                continue
            try:
                fid = int(e.from_id)
                tid = int(e.to_id)
            except (TypeError, ValueError, AttributeError):
                continue
            if {fid, tid} != {int(target_pid), int(actual_pid)}:
                continue
            if ref_x is not None and getattr(e, "trigger_x", None) is not None:
                try:
                    if abs(float(e.trigger_x) - float(ref_x)) > float(max_dx):
                        continue
                except (TypeError, ValueError):
                    pass
            return True
        return False

    def _verify(self) -> None:
        pending = self.pending or {}
        edge = pending.get("edge")
        evidence = pending.get("evidence") or {}
        # 2026-12-21：战斗接管干扰豁免——接管期间动作被打断/角色被打怪带走时，
        # 已见 rope_seen 或执行器已 ok 的 VERIFY 不算动作失败（否则 6 次把平台移出目标池）。
        _combat_exempt = bool(
            pending.get("combat_interfered")
            and (evidence.get("rope_seen") or pending.get("execute_ok")))
        unexpected = evidence.get("unexpected_platform")
        # 拉黑平台（2026-12-20）：不当作平台处理——evidence 或当前归属是拉黑平台时
        # 都不算 V5 意外平台（配合 MotionController._unexpected_platform 的忽略）。
        _blocked = self._blocked_pids()
        if unexpected is not None and unexpected in _blocked:
            unexpected = None
        if (edge is not None and self.current_pid is not None
                and self.current_pid not in (int(edge.from_id), int(edge.to_id))
                and self.current_pid not in _blocked):
            # 29a（2026-12-17）：只有「贴面」的意外平台才算掉层——下落/跳跃途中被 y 容差带
            # 误归时 |world_y − snapped_y| 几十 px（实测 76px），这里直接不算 V5。
            # 2027-01-02：在绳上时宿主 snapped_pos[1] 会被覆写成 world_y（差值恒 0），
            # 因此优先用图节点真实表面 y 计算贴面距离，且绳类动作仍在绳上时不判 V5。
            obs = self.observation
            wp = obs.get("world_pos") or obs.get("snapped_pos")
            sp = obs.get("snapped_pos")
            _act = str(getattr(edge, "action", ""))
            if _act in self.ROPE_ACTIONS and bool(obs.get("on_rope")):
                fit = False
            else:
                fit = True
                if wp is not None:
                    _exp_y = None
                    try:
                        _nd = (getattr(self.graph, "nodes", None) or {}).get(
                            int(self.current_pid))
                        if _nd is not None:
                            _exp_y = float(_nd.surface_y_at(float(wp[0]))) - 45.0
                    except Exception:
                        _exp_y = None
                    if _exp_y is None and sp is not None:
                        _exp_y = float(sp[1])
                    if _exp_y is not None:
                        fit = abs(float(wp[1]) - _exp_y) <= V5_FIT_Y_TOL
            if fit:
                unexpected = self.current_pid
        # 绳顶紧贴连续台接缝（如 101030101 R12 距 P34/P32 接缝仅 1px）：爬顶成功后
        # 16px 量化可能落在相邻 WALK 连通台面上，不算掉层失败，免计边失败直接续寻路。
        if (unexpected is not None
                and edge is not None
                and pending.get("execute_ok")
                and str(getattr(edge, "action", "")) in self.ROPE_ACTIONS
                and self.current_pid is not None
                and int(unexpected) == int(self.current_pid)
                and self._is_seam_walk_neighbor(
                    int(edge.to_id), int(self.current_pid),
                    getattr(edge, "trigger_x", None))):
            obs = self.observation
            wp = obs.get("world_pos") or obs.get("snapped_pos")
            _to_nd = (getattr(self.graph, "nodes", None) or {}).get(int(edge.to_id))
            _seam_y_ok = (wp is not None and _to_nd is not None
                          and abs(float(wp[1]) - (float(_to_nd.y) - 45.0))
                          <= self.verify_y_tol)
            if _seam_y_ok:
                self.log("· [校验] 爬绳顶接缝落入相邻连续面 P%d（邻接 P%d），免计失败直接续寻路"
                         % (int(self.current_pid), int(edge.to_id)))
                self.pending = None
                self.recovery_level = 0
                self.recovery_edge = None
                self._level3_zero_drops = 0
                self.recover_immediate = False
                self._set_phase(PatrolPhase.OBSERVE, "绳顶接缝落入相邻连续面")
                return
        if unexpected is not None:
            if _combat_exempt:
                self._combat_interfered_reset()
                return
            self._enter_recover("V5 掉层/落点不符 P%s，立即重算" % unexpected,
                                immediate=True)
            return
        pid_ok, y_ok, action_ok, detail = self._verify_action()
        self.last_verify = {"pid_ok": pid_ok, "y_ok": y_ok, "action_ok": action_ok,
                            "detail": detail, "pid": self.current_pid}
        if pid_ok and y_ok and action_ok:
            self._level3_zero_drops = 0
            self._set_phase(PatrolPhase.ARRIVED, detail)
            return
        elapsed = self._clock() - float((self.pending or {}).get(
            "verify_started", self._clock()))
        if elapsed + 1e-9 < self.verify_window:
            return
        # 2026-12-17 #37：动作已见落点（landing_seen）但 pid 归属仍停在源台（归属刷新
        # 滞后，P15→P13 实测 pid=15/13）→ 延窗等归属刷新，别立刻判失败触发安全位拉回。
        if ((evidence.get("landing_seen") or evidence.get("rope_seen"))
                and self.current_pid is not None
                and int(self.current_pid) == int(edge.from_id)
                and elapsed < self.verify_window + VERIFY_LANDING_EXTEND_S):
            return
        if _combat_exempt:
            self._combat_interfered_reset()
            return
        self._enter_recover("VERIFY 失败（%s）" % detail)

    def _enter_recover(self, reason: str, count_edge: bool = True,
                       immediate: bool = False) -> None:
        pending = self.pending
        if pending and pending.get("edge") is not None:
            self.recovery_edge = pending["edge"]
        elif self.edge is not None:
            self.recovery_edge = self.edge
        if count_edge and pending:
            key = pending.get("key")
            if key:
                self.failures[key] = int(self.failures.get(key, 0)) + 1
                reason += " · 边失败=%d" % self.failures[key]
                # 审计 A3（2026-12-19）：同一边连续失败 ≥2 次立即拉黑 _fm.EDGE_BLOCK_S，
                # 不再等三级恢复才拉黑——跳抓类动作单次失败阻塞 10s+（实测 VERIFY
                # 失败 136 次 ≈ 22 分钟空转），早拉黑早绕行。
                if _fm.EDGE_BLOCK_S > 0 and int(self.failures[key]) >= 2:
                    self.edge_block_until[key] = self._clock() + _fm.EDGE_BLOCK_S
                    reason += " · 边拉黑%.0fs" % float(_fm.EDGE_BLOCK_S)
                    # 失败跳过护栏：同边连续失败 ≥2 次时将该目标台放入 30s 怪多优先冷却并解除死磕锁定
                    try:
                        _fto = int(pending.get("to", -1))
                    except (TypeError, ValueError):
                        _fto = -1
                    if _fto >= 0:
                        self._mob_target_cooldown_until[_fto] = self._clock() + 30.0
                        if self.saved_target_pid is not None and int(self.saved_target_pid) == _fto:
                            self.saved_target_pid = None
                            self.saved_path = []
                            self._saved_target_from_live = False
                            self._saved_target_mobs = 0
            # 节点级失败计数：同一平台累计失败达阈值 → 标记动态/不可信，
            # 暂时移出巡路目标池（移动平台拓扑里是静态节点，反复重试只会空转）。
            try:
                _to = int(pending.get("to", -1))
            except (TypeError, ValueError):
                _to = -1
            if _to >= 0:
                self.node_failures[_to] = int(self.node_failures.get(_to, 0)) + 1
                if (self.dynamic_threshold > 0
                        and int(self.node_failures[_to]) >= self.dynamic_threshold
                        and _to not in self.dynamic_nodes):
                    self.dynamic_nodes.add(_to)
                    self._dynamic_retry_at = self._clock() + self.dynamic_retry_s
                    self.log("⚠️ [全图·巡路] 平台 P%d 连续 %d 次动作失败，"
                             "标记动态/不可信并移出目标池（%.0fs 后重试）" % (
                                 _to, self.node_failures[_to],
                                 self.dynamic_retry_s))
        self.recovery_reason = reason
        self.recover_immediate = bool(immediate)
        # 掉层立即重算不再强抬恢复等级（之前 max(1, ...) 会把等级一路带高，没到台就锁死三级）；
        # 由 _recover 第一级分支在 recover_immediate 时跳过源台微动作/安全位，直接按新位置重算。
        self.pending = None
        self.edge = None
        self.stall_origin = None
        self._set_phase(PatrolPhase.RECOVER, reason)

    def _already_on_target(self, edge) -> bool:
        """2026-12-17 #37：黄点已落在目标台上（x 在目标台范围、不在源台范围、y 贴目标
        台面），只是 pid 归属还没刷新——此时不该做源台微动作/安全位拉回。"""
        if edge is None:
            return False
        to_node = self.graph.nodes.get(int(edge.to_id))
        from_node = self.graph.nodes.get(int(edge.from_id))
        if to_node is None:
            return False
        obs = self.observation or {}
        pos = obs.get("world_pos") or obs.get("snapped_pos")
        if not pos or len(pos) < 2:
            return False
        try:
            x, y = float(pos[0]), float(pos[1])
        except (TypeError, ValueError):
            return False
        if not (float(to_node.x_min) - 6.0 <= x <= float(to_node.x_max) + 6.0):
            return False
        if from_node is not None and (
                float(from_node.x_min) - 6.0 <= x <= float(from_node.x_max) + 6.0):
            return False
        # world_pos / snapped_pos 的 y 是「平台面 y − 45」口径
        return abs(y - (float(to_node.y) - 45.0)) <= 40.0

    def _safe_reposition(self) -> bool:
        """05 §6.3：首次失败后回该边安全起跳/触发点，再允许重试。"""
        edge = self.recovery_edge
        if edge is None or self.current_pid != int(edge.from_id):
            return True                    # 已离开源台：必须按新位置寻路，不盲走回旧台
        if self._already_on_target(edge):
            return True                    # #37：人已在目标台（pid 归属滞后），不拉回
        node = self.graph.nodes.get(self.current_pid)
        if node is None:
            return False
        target = (getattr(edge, "takeoff_x", None)
                  if getattr(edge, "takeoff_x", None) is not None
                  else getattr(edge, "trigger_x", None))
        if target is None:
            target = 0.5 * (float(node.x_min) + float(node.x_max))
        margin = effective_safe_margin(getattr(self.motion, "speed_pct", 100.0))
        lo, hi = float(node.x_min) + margin, float(node.x_max) - margin
        if hi > lo:
            target = min(max(float(target), lo), hi)
            # #15：回位点加 ±5px 随机抖动，不每次都回同一像素
            target = min(max(float(target) + random.uniform(-5.0, 5.0), lo), hi)
        self.log("· [安全位] P%d 重试前回到 x=%.1f" % (self.current_pid, float(target)))
        if self.is_executing_async():
            return False
        if hasattr(self.motion, "clear_cancel"):
            self.motion.clear_cancel()
        return bool(self.motion.walk_to_x(
            float(target), tolerance=ALIGN_TOL, timeout_sec=WALK_TIMEOUT,
            platform_bounds=(node.x_min, node.x_max), safe_margin=margin,
            speed_scale=0.5))

    def _recover(self) -> None:
        if self.is_executing_async():
            return
        if hasattr(self.motion, "clear_cancel"):
            self.motion.clear_cancel()
        edge = self.recovery_edge
        failures = int(self.failures.get(self._key(edge), 0)) if edge is not None else 0
        level = self.recovery_level + 1
        if failures >= 2:
            level = max(2, level)
        if level == 1:
            self.recovery_level = 1
            if self.recover_immediate:
                # V5 掉层：安全位/源台已不可信，不做源台微动作也不回安全位，直接按新位置重算
                self.log("[全图·恢复] 第一级：掉层重算（跳过微动作/安全位）")
            else:
                if self._already_on_target(edge):
                    # #37：人已在目标台但 pid 归属还没刷新——不做源台微动作也不拉回
                    self.log("· [安全位] 已在目标台 P%d（归属未刷新），不拉回"
                             % int(edge.to_id))
                else:
                    self.log("[全图·恢复] 第一级：微动作脱困 + 安全位重试")
                    # #15：优先朝平台中心方向退（安全侧），防随机往台沿退
                    _mdir = None
                    try:
                        _node = self.graph.nodes.get(self.current_pid)
                        _wp = (self.observation.get("world_pos")
                               or self.observation.get("snapped_pos"))
                        if _node is not None and _wp is not None:
                            _cx = 0.5 * (float(_node.x_min) + float(_node.x_max))
                            _mdir = KEY_LEFT if float(_wp[0]) > _cx else KEY_RIGHT
                    except Exception:
                        _mdir = None
                    try:
                        self.motion.micro_unstuck(_mdir)
                    except TypeError:
                        self.motion.micro_unstuck()
                    if getattr(self.motion, "last_walk_priority_interrupted", False):
                        self._set_phase(PatrolPhase.OBSERVE, "恢复被攻击中断")
                        return
                    if not self._safe_reposition():
                        self.log("⚠️ [安全位] 回位失败，下一帧按最新位置重算")
            self._set_phase(PatrolPhase.OBSERVE, "第一级恢复完成")
        elif level == 2:
            self.recovery_level = 2
            self.log("[全图·恢复] 第二级：失败边已拉黑（A3 第二次失败即拉黑 %.0fs），"
                     "A* 备用绕行（累计失败 %d）" % (float(_fm.EDGE_BLOCK_S), failures))
            self._set_phase(PatrolPhase.OBSERVE, "拓扑避障重寻路")
        else:
            self.recovery_level = 3
            # 当前平台没有下层边（DOWN_JUMP/WALK_*_DROP/JUMP_*_LONG_DROP）时，
            # 平地上 Down+Jump 不会有下落证据，直接跳过强制下跳，别空转。
            _edges = getattr(self.graph, "edges", None)
            _has_drop = None
            if _edges is not None:
                _has_drop = any(
                    int(getattr(_e, "from_id", -1)) == int(self.current_pid or -1)
                    and str(getattr(_e, "action", "")) in self.DROP_ACTIONS
                    for _e in _edges)
            if ((self.current_pid is None
                 or self.current_pid not in self.graph.nodes)
                    and _has_drop is not True):
                # 平台未知（多半挂在绳上/归属未刷新）或当前站在被拉黑平台（已从过滤后的
                # 拓扑里删掉，不在 graph.nodes）：没有源台可强制下跳，别在三级别里空转——
                # 做一次「方向键+跳」脱困并重置等级，下一轮回 OBSERVE 重新等归属。
                self.log("[全图·恢复] 第三级：当前平台未知，改用「方向键+跳」脱困后重新观察")
                try:
                    self.motion.micro_unstuck(force_combo=True)
                except TypeError:
                    self.motion.micro_unstuck()
                self.recovery_level = 0
                self.recovery_edge = None
                self._set_phase(PatrolPhase.OBSERVE, "方向+跳脱困后重新观察")
                self.recover_immediate = False
                return
            if _has_drop is False:
                self._level3_zero_drops = int(
                    getattr(self, "_level3_zero_drops", 0)) + 1
                if self._level3_zero_drops >= 2:
                    self.log("[全图·恢复] 第三级：当前平台 P%s 无下层边且连续 %d 次无进展，"
                             "改做微动作脱困" % (self.current_pid, self._level3_zero_drops))
                    _mdir = None
                    try:
                        _node = self.graph.nodes.get(self.current_pid)
                        _wp = (self.observation.get("world_pos")
                               or self.observation.get("snapped_pos"))
                        if _node is not None and _wp is not None:
                            _cx = 0.5 * (float(_node.x_min) + float(_node.x_max))
                            _mdir = KEY_LEFT if float(_wp[0]) > _cx else KEY_RIGHT
                    except Exception:
                        _mdir = None
                    try:
                        self.motion.micro_unstuck(_mdir)
                    except TypeError:
                        self.motion.micro_unstuck()
                    self.recovery_level = 0
                    self._level3_zero_drops = 0
                else:
                    self.log("[全图·恢复] 第三级：当前平台 P%s 无下层边，跳过强制下跳"
                             % self.current_pid)
            else:
                self.log("[全图·恢复] 第三级：强制下跳到稳定层并清空运行时惩罚")
                drops = int(self.motion.force_drop_to_bottom())
                if drops > 0:
                    self._level3_zero_drops = 0
                else:
                    # 平地上 Down+Jump 不产生下落证据；连续 3 次空转说明强制下跳
                    # 无法推进（如平台归属缺失），退出第三级循环并重置恢复级别，
                    # 改由 OBSERVE 重新锚定，避免每秒一次的死循环。
                    self._level3_zero_drops = int(
                        getattr(self, "_level3_zero_drops", 0)) + 1
                    if self._level3_zero_drops >= 3:
                        self.log("⚠️ [恢复3] 连续 %d 次无下落证据，退出强制下跳循环，"
                                 "重置恢复级别重新观察" % self._level3_zero_drops)
                        self.recovery_level = 0
                        self._level3_zero_drops = 0
            # BUG-14：这里原先把 failures/visited 一起清空，刚失败的边立刻又被选中，
            # 同一跳边可以无限重试（实测 46 次三级恢复全卡在 P46→P50）。
            # 改为保留失败计数，并把反复失败的边拉黑 _fm.EDGE_BLOCK_S 秒，让寻路先换路。
            _blocked = 0
            if _fm.EDGE_BLOCK_S > 0:
                for _k, _cnt in list(self.failures.items()):
                    if int(_cnt) >= 2:
                        self.edge_block_until[_k] = self._clock() + _fm.EDGE_BLOCK_S
                        _blocked += 1
            if _blocked:
                # 日志去重：同一条数 5s 内（或恢复级别没变）只打一次，
                # 之前每次恢复都刷一条（实测连续 36 秒每秒一条）。
                _now_l = self._clock()
                _last_l = getattr(self, "_edge_block_log_at", None)
                _last_n = getattr(self, "_edge_block_log_n", None)
                if (_last_l is None or _blocked != _last_n
                        or _now_l - float(_last_l) >= 5.0):
                    self._edge_block_log_at = _now_l
                    self._edge_block_log_n = _blocked
                    self.log("⚠️ [恢复3] 拉黑反复失败的边 %d 条（%ds）"
                             % (_blocked, int(_fm.EDGE_BLOCK_S)))
            # 不再清空 visited：三级恢复清空会丢遍历进度，导致在已访问平台间原地打转
            # （01:02~01:09 实测只覆盖 9/21）；遍历完成时 _plan 自会重置。
            self.recovery_edge = None
            self._set_phase(PatrolPhase.OBSERVE, "强制重置后重新观察")
        self.recover_immediate = False

    def _movement_stalled(self) -> bool:
        """05 §6.1 的巡逻态 3.5s/12px 判据；驻留/恢复/站位不累计。"""
        if self.phase not in (PatrolPhase.OBSERVE, PatrolPhase.PLAN):
            self.stall_origin = None
            return False
        pos = self.observation.get("world_pos")
        if not pos:
            self.stall_origin = None
            return False
        now = self._clock()
        x, y = float(pos[0]), float(pos[1])
        if self.stall_origin is None:
            self.stall_origin = (x, y, now)
            return False
        ox, oy, started = self.stall_origin
        if abs(x - ox) >= 12.0 or abs(y - oy) >= 12.0:
            self.stall_origin = (x, y, now)
            return False
        return now - started >= 3.5

    def _arrived(self) -> None:
        pending = self.pending
        pid = self.current_pid
        # 黄点在平台接缝处来回抖（实测 ARRIVED 判 21/21 通过后 0.1s 又读成 P22），
        # 用 VERIFY 判定那一刻的 pid 快照，别让实时读数推翻刚通过的判定、白跑一轮恢复。
        snapshot = (self.last_verify or {}).get("pid")
        if (snapshot is not None and pending
                and int(snapshot) == int(pending.get("to", -1))):
            pid = int(snapshot)
        if pid is None or (pending and pid != int(pending.get("to", -1))):
            self._enter_recover("ARRIVED 平台与待验证目标不一致", count_edge=False)
            return
        self.visited.add(pid)
        self._arrived_count += 1
        now = float(self._clock())
        self.last_visit_at[pid] = now
        if pending and pending.get("key"):
            self.failures.pop(pending["key"], None)
            # 到达成功：该边的失败拉黑一并解除（A3 的提前拉黑不能阻碍已成功路径）
            self.edge_block_until.pop(pending["key"], None)
        # 到达成功：清掉该平台的失败计数，动态/不可信标记一并解除（时好时坏
        # 的平台下次再累计失败会重新标记）。
        self.node_failures.pop(pid, None)
        self.dynamic_nodes.discard(pid)
        self._mob_target_cooldown_until.pop(pid, None)
        self._arrive_dir = self._direction_from_edge(
            (pending or {}).get("edge"))
        self.pending = None
        self.edge = None
        is_transit = bool(
            (self.saved_target_pid is not None and int(pid) != int(self.saved_target_pid))
            or (self.target_pid is not None and int(pid) != int(self.target_pid))
        )
        if self.saved_target_pid is not None and int(pid) == int(self.saved_target_pid):
            self.saved_target_pid = None
            self.saved_path = []
            self._saved_target_from_live = False
            self._saved_target_mobs = 0
        elif self.saved_path:
            # 若下一条边起点正好是当前 pid，保留剩余路径
            _next_idx = next((i for i, e in enumerate(self.saved_path)
                              if int(e.from_id) == int(pid)), None)
            self.saved_path = (list(self.saved_path[_next_idx:])
                               if _next_idx is not None else [])
        self.recovery_level = 0
        self._level3_zero_drops = 0
        self.recovery_edge = None
        self.recover_immediate = False
        self.log("[全图·巡路] ✔ 到达 P%d" % pid)
        # 落地/到台续跑：通知 motion/driver 下一段起步用短反应延迟（#1）
        _note = getattr(self.motion, "note_arrival", None)
        if callable(_note):
            try:
                _note()
            except Exception:
                pass
        try:
            _dwell = max(0.0, float(self.dwell_sampler()))
        except Exception:
            _dwell = 0.0
        self._arrived_dwell = _dwell
        self._roam_target_x = None
        if _dwell <= 0.0:
            # 驻留=0：仅在到达最终目标台（非中途过路台）且当前台无实时怪时，才按概率顺路多走半段
            live_here = self._query_live_mobs(now).get(int(pid), 0)
            if (not is_transit
                    and live_here <= 0
                    and self.roam_prob > 0.0
                    and self.get_explicit_target() is None
                    and self._last_roam_pid != pid
                    and self._dwell_uniform(0.0, 1.0) < self.roam_prob):
                _rnode = self.graph.nodes.get(pid)
                _rx = (self._pick_roam_target_x(pid, _rnode)
                       if _rnode is not None else None)
                if _rx is not None:
                    self._roam_target_x = _rx
                    self._last_roam_pid = pid
                    self._set_phase(PatrolPhase.POSITIONING,
                                    "P%d 顺路多走半段 → x=%.0f" % (pid, _rx))
                    return
            self._last_roam_pid = None
            # 驻留=0（fullmap_dwell_s 默认 (0,0)）：不走位到台中也不停留，直接选下一平台遍历
            self._set_phase(PatrolPhase.OBSERVE,
                            "途经 P%d，继续赶路" % pid if is_transit else "驻留=0，直接遍历下一平台")
            return
        self._last_roam_pid = None
        self._set_phase(PatrolPhase.POSITIONING, "P%d 中部驻留点" % pid)

    def _finish_position(self, pid: int, ok: bool) -> None:
        dwell = self._arrived_dwell
        self._arrived_dwell = None
        if getattr(self.motion, "last_walk_priority_interrupted", False):
            self._set_phase(PatrolPhase.OBSERVE, "站位被攻击中断")
            return
        if not ok:
            if dwell is not None and dwell <= 0.0:
                self._set_phase(PatrolPhase.OBSERVE, "顺路多走未到位，直接换层")
                return
            self._enter_recover("POSITIONING 未到 P%d 驻留点" % pid, count_edge=False)
            return
        if dwell is None:
            dwell = max(0.0, float(self.dwell_sampler()))
        if dwell <= 0.0:
            self._set_phase(PatrolPhase.OBSERVE, "顺路多走完成，准备换层")
            return
        self.dwell_until = self._clock() + dwell
        self._set_phase(PatrolPhase.DWELLING, "P%d 停留 %.2fs" % (pid, dwell))

    def _position(self) -> None:
        if self._async_runner is not None:
            if self._async_runner.is_running():
                return
            pos_ctx = getattr(self, "_async_pos_ctx", None)
            if pos_ctx is not None:
                finished, ok, _err = self._async_runner.poll()
                if not finished:
                    return
                self._async_pos_ctx = None
                if _err is not None:
                    if not isinstance(_err, Exception):
                        raise _err
                    self.log("⚠️ [巡路·异步] 驻留走位异常：%s: %s"
                             % (type(_err).__name__, _err))
                self._finish_position(pos_ctx, bool(ok))
                return
        pid = self.current_pid
        node = self.graph.nodes.get(pid)
        if node is None:
            self._enter_recover("POSITIONING 当前平台未知", count_edge=False)
            return
        if self._roam_target_x is not None:
            target_x = float(self._roam_target_x)
            self._roam_target_x = None
        else:
            target_x = self._dwell_target_x(pid, node)
            if self.dwell_point_mode == DWELL_POINT_MODE_ARRIVAL_BIAS:
                self.log("· [驻留点] P%d 目标 x=%.1f（到达偏置/前瞻）" % (pid, target_x))
        if hasattr(self.motion, "clear_cancel"):
            self.motion.clear_cancel()
        if self._async_runner is not None:
            self._async_pos_ctx = int(pid)
            bounds = (node.x_min, node.x_max)
            def _run_pos():
                if hasattr(self.motion, "is_canceled") and self.motion.is_canceled():
                    return False
                return self.motion.walk_to_x(
                    target_x, tolerance=WALK_TOL, timeout_sec=WALK_TIMEOUT,
                    platform_bounds=bounds, arrive_jitter_px=3.0)
            self._async_runner.start(_run_pos)
            return
        ok = self.motion.walk_to_x(
            target_x, tolerance=WALK_TOL, timeout_sec=WALK_TIMEOUT,
            platform_bounds=(node.x_min, node.x_max),
            arrive_jitter_px=3.0)
        self._finish_position(int(pid), bool(ok))

    def _pick_roam_target_x(self, pid, node) -> Optional[float]:
        """在当前平台安全区间内顺路多走半段；若有静态刷怪区 spawn_x_range 则优先覆盖刷怪带。"""
        if node is None:
            return None
        margin = effective_safe_margin(getattr(self.motion, "speed_pct", 100.0))
        lo = float(node.x_min) + margin
        hi = float(node.x_max) - margin
        if hi - lo < self.roam_min_span_px:
            return None
        obs = self.observation or {}
        pos = obs.get("world_pos") or obs.get("snapped_pos")
        if not pos or len(pos) < 2:
            return None
        try:
            base = min(max(float(pos[0]), lo), hi)
        except (TypeError, ValueError):
            return None
        # 若平台带有静态刷怪范围（sakaliliqu/map life.mobs），优先朝刷怪范围有效区间移动
        s_rng = getattr(node, "spawn_x_range", None)
        eff_lo, eff_hi = lo, hi
        if s_rng and len(s_rng) == 2:
            try:
                slo = max(lo, min(hi, float(s_rng[0])))
                shi = max(lo, min(hi, float(s_rng[1])))
                if shi - slo >= 40.0:
                    eff_lo, eff_hi = slo, shi
            except (TypeError, ValueError):
                pass
        left_room = max(0.0, base - eff_lo)
        right_room = max(0.0, eff_hi - base)
        if abs(right_room - left_room) <= 20.0:
            side = 1.0 if self._dwell_uniform(0.0, 1.0) < 0.5 else -1.0
        else:
            side = 1.0 if right_room > left_room else -1.0
        room = right_room if side > 0 else left_room
        if room < 40.0:
            return None
        frac = self._dwell_uniform(self.roam_frac_range[0], self.roam_frac_range[1])
        cand = min(max(base + side * room * frac, lo), hi)
        safe = self._avoid_dwell_danger(
            cand, lo, hi, self._dwell_danger_points(pid),
            max(0.0, float(self.dwell_danger_radius)))
        if safe is None or abs(safe - base) < 25.0:
            return None
        return float(safe)

    # ---------- 驻留点拟人化（A+B：到达偏置 + 前瞻站位）----------

    def _interrupt_observe_sampled(self) -> float:
        """中断/战斗结束后的观察停顿：默认随机 (lo, hi)，不小于 29b 冷却下限。

        2026-12-20：配置为 (0, 0) 时完全不加停顿（用户要求去掉打怪后的观察时间），
        也不再吃 INTERRUPT_COOLDOWN_S 下限。
        """
        lo, hi = self.interrupt_observe_s
        if float(lo) <= 0.0 and float(hi) <= 0.0:
            return 0.0
        return max(float(INTERRUPT_COOLDOWN_S), self._dwell_uniform(lo, hi))

    def note_combat_start(self) -> None:
        """2026-12-21：外层进入战斗接管（fullmap_combat_yield False→True）时调用。

        - 记接管开始时刻，note_combat_end 里把 VERIFY 的 verify_started 往后推等量时间
          （暂停 VERIFY 计时；原来接管 10~20s 直接把 0.3s 窗口耗尽 → 一结束就判失败）；
        - 给当前 pending 打上 combat_interfered：接管期间角色被打怪带走/掉回源台时，
          抓绳已见 rope_seen（或执行器已 ok）的 VERIFY 不计动作失败（不再 6 次移出平台）。
        """
        self._combat_since = self._clock()
        self._local_mob_wait_since = None
        self._local_mob_hold_until = 0.0
        if self.is_executing_async():
            self.cancel_async()
        if self.pending is not None:
            self.pending["combat_interfered"] = True

    def _resume_verify_after_combat(self) -> None:
        """把战斗接管占用的时间从 VERIFY 窗口里扣掉（verify_started 顺延）。"""
        now = self._clock()
        _start = getattr(self, "_combat_since", None)
        self._combat_since = None
        if _start is None or self.pending is None:
            return
        try:
            _pause = max(0.0, now - float(_start))
            self.pending["verify_started"] = (
                float(self.pending.get("verify_started", now)) + _pause)
        except (TypeError, ValueError):
            pass

    def _combat_interfered_reset(self) -> None:
        """战斗接管干扰导致 VERIFY 不通过：不计边/节点失败，清 pending 回 OBSERVE 重算。"""
        self.pending = None
        self.edge = None
        self.recovery_level = 0
        self.log("· [全图·巡路] 战斗接管干扰（VERIFY 不计失败），回 OBSERVE 重算")
        self._set_phase(PatrolPhase.OBSERVE, "战斗接管干扰，不计失败重算")

    def note_combat_end(self) -> None:
        """宿主 P8 战斗/聚怪接管结束时调用：恢复 VERIFY 计时 + 按观察停顿延迟下一次重算。

        实测「接管结束→PLAN→EXECUTE→再被攻击中断」每 1s 一轮（14:05:25→28→29），
        人打完一波怪会先停一下再继续走，而不是立刻折返。
        2026-12-20：观察停顿配置为 (0,0) 时不等，直接立即重算（不打“观察”日志）。
        """
        try:
            self.motion.stop()
        except Exception:
            pass
        self._resume_verify_after_combat()
        self._local_mob_wait_since = None
        self._local_mob_hold_until = 0.0
        now = self._clock()
        _wait = self._interrupt_observe_sampled()
        if _wait <= 1e-6:
            self.log("· [全图·巡路] 战斗接管结束，立即重算")
            return
        hold = now + _wait
        if hold > float(getattr(self, "_interrupt_hold_until", 0.0) or 0.0):
            self._interrupt_hold_until = hold
        self.log("· [全图·巡路] 战斗接管结束，观察 %.2fs 后重算" % (hold - now))

    def _direction_from_edge(self, edge) -> int:
        """ARRIVED 时记录水平到达朝向；爬梯/下跳/传送不推断，返回 0 交 vx 兜底。"""
        if edge is None:
            return 0
        action = str(getattr(edge, "action", ""))
        if action in ("CLIMB_UP", "CLIMB_DOWN", "DOWN_JUMP", "PORTAL"):
            return 0
        try:
            tx = getattr(edge, "trigger_x", None)
            if tx is None:
                tx = getattr(edge, "takeoff_x", None)
            lx = getattr(edge, "landing_x", None)
            if tx is not None and lx is not None:
                d = float(lx) - float(tx)
                if abs(d) > 1.0:
                    return 1 if d > 0 else -1
            fnode = self.graph.nodes.get(int(edge.from_id))
            tnode = self.graph.nodes.get(int(edge.to_id))
            if fnode is not None and tnode is not None:
                fc = 0.5 * (float(fnode.x_min) + float(fnode.x_max))
                tc = 0.5 * (float(tnode.x_min) + float(tnode.x_max))
                if abs(tc - fc) > 1.0:
                    return 1 if tc > fc else -1
        except (TypeError, ValueError, AttributeError):
            return 0
        return 0

    def _peek_next_edge(self, pid):
        """只读预取下一动作边（不改 visited/状态），供 B 前瞻站位使用。"""
        try:
            explicit = self.get_explicit_target()
            _blocked = self._blocked_pids()
            if explicit is not None:
                explicit = int(explicit)
                if explicit == pid or explicit in _blocked:
                    return None
                path = self.graph.find_path(pid, explicit, edge_penalty_fn=self._penalty)
                return path[0] if path else None
            allowed = self._target_pool()
            pool = [int(p) for p in self.graph.nodes
                    if (allowed is None or int(p) in allowed)
                    and int(p) not in self.dynamic_nodes
                    and int(p) not in _blocked]
            # 2026-12-19：勾选平台只剩当前这一台时，真实 _plan 是原地驻留 3s 复检
            # 勾选（不选边）；前瞻若退回全图候选会朝一个不会走的边偏，驻留点被带偏。
            if allowed is not None and len(pool) <= 1:
                return None
            pick = None
            if self._prefer_most_mobs_enabled():
                _now_p = float(self._clock())
                _lm_p = self._query_live_mobs(_now_p)
                _lp = self._best_target_most_mobs(pid, pool, _lm_p, _now_p)
                if _lp is not None:
                    pick = (_lp[0], _lp[1], _lp[2])
            if pick is None:
                candidates = [p for p in pool if p not in self.visited]
                if not candidates:
                    candidates = [p for p in pool if p != pid]
                pick = self._best_target(pid, candidates) if candidates else None
            if pick is None and allowed is not None:
                candidates = [int(p) for p in self.graph.nodes
                              if int(p) != pid and int(p) not in self.visited
                              and int(p) not in self.dynamic_nodes
                              and int(p) not in _blocked]
                pick = self._best_target(pid, candidates) if candidates else None
            return pick[2][0] if pick and pick[2] else None
        except Exception:
            return None

    @staticmethod
    def _edge_anchor_x(edge):
        """动作边站位锚点 x：优先起跳/触发点，再退回触发窗中点。"""
        if edge is None:
            return None
        for attr in ("takeoff_x", "trigger_x"):
            val = getattr(edge, attr, None)
            if val is not None:
                try:
                    return float(val)
                except (TypeError, ValueError):
                    continue
        for attr in ("trigger_x_range", "takeoff_x_range"):
            rng = getattr(edge, attr, None)
            if rng:
                try:
                    return 0.5 * (float(rng[0]) + float(rng[1]))
                except (TypeError, ValueError, IndexError):
                    continue
        return None

    def _dwell_danger_points(self, pid):
        """平台内需避开的锚点：梯绳、传送门、下跳触发点（±dwell_danger_radius）。"""
        pts = []
        try:
            for ld in getattr(self.graph, "ladders", None) or []:
                try:
                    if (getattr(ld, "bottom_platform_id", None) == pid
                            or getattr(ld, "top_platform_id", None) == pid):
                        pts.append(float(ld.x))
                except (TypeError, ValueError, AttributeError):
                    continue
            edges = None
            getter = getattr(self.graph, "get_outgoing_edges", None)
            if callable(getter):
                try:
                    edges = list(getter(pid) or [])
                except Exception:
                    edges = None
            if edges is None:
                edges = [e for e in (getattr(self.graph, "edges", None) or [])
                         if int(getattr(e, "from_id", -1)) == int(pid)]
            for e in edges:
                act = str(getattr(e, "action", ""))
                if act != "PORTAL" and act not in self.DROP_ACTIONS:
                    continue
                try:
                    tx = float(e.trigger_x)
                except (TypeError, ValueError, AttributeError):
                    continue
                pts.append(tx)
        except Exception:
            pass
        return pts

    @staticmethod
    def _avoid_dwell_danger(cand, lo, hi, hazards, radius):
        """候选点落入危险区时推到最近的可站一侧；无法避让返回 None。"""
        if not hazards or radius <= 0.0:
            return cand
        for _ in range(len(hazards) + 2):
            conflict = None
            for h in hazards:
                if abs(cand - float(h)) < radius - 1e-6:
                    conflict = float(h)
                    break
            if conflict is None:
                return cand
            options = []
            for opt in (conflict - radius, conflict + radius):
                if lo - 1e-6 <= opt <= hi + 1e-6:
                    options.append(min(max(opt, lo), hi))
            if not options:
                return None
            cand = min(options, key=lambda o: abs(o - cand))
        return None if any(abs(cand - float(h)) < radius - 1e-6 for h in hazards) else cand

    def _dwell_uniform(self, lo: float, hi: float) -> float:
        hi = max(float(lo), float(hi))
        try:
            return float(self._dwell_rng(float(lo), hi))
        except Exception:
            return 0.5 * (float(lo) + hi)

    def _dwell_target_x(self, pid, node) -> float:
        """驻留点 x：center 保持原版平台中心；arrival_bias 启用 A+B 拟人化。"""
        center = 0.5 * (float(node.x_min) + float(node.x_max))
        if self.dwell_point_mode != DWELL_POINT_MODE_ARRIVAL_BIAS:
            return center
        x_min, x_max = float(node.x_min), float(node.x_max)
        margin = effective_safe_margin(getattr(self.motion, "speed_pct", 100.0))
        lo, hi = x_min + margin, x_max - margin
        span = hi - lo
        if span < DWELL_MIN_SPAN_PX:
            return center
        obs = self.observation or {}
        pos = obs.get("world_pos") or obs.get("snapped_pos")
        if not pos or len(pos) < 2:
            return center
        try:
            x_now = float(pos[0])
        except (TypeError, ValueError):
            return center
        base = min(max(x_now, lo), hi)

        # 到达朝向：优先 ARRIVED 动作边的水平方向，其次速度符号，再次下一动作方向兜底。
        arrive_dir = int(getattr(self, "_arrive_dir", 0) or 0)
        if arrive_dir == 0:
            try:
                vx = float(obs.get("vx"))
                if abs(vx) > 1.0:
                    arrive_dir = 1 if vx > 0 else -1
            except (TypeError, ValueError):
                pass
        next_edge = self._peek_next_edge(pid)
        nx = self._edge_anchor_x(next_edge)
        nx_dist = abs(float(nx) - base) if nx is not None else 0.0
        if arrive_dir == 0 and nx is not None and nx_dist > 1.0:
            arrive_dir = 1 if float(nx) > base else -1

        hazards = self._dwell_danger_points(pid)
        last = self._dwell_last_x.get(int(pid))
        min_shift = min(max(0.0, float(self.dwell_repeat_shift)), span * 0.35) \
            if last is not None else 0.0
        radius = max(0.0, float(self.dwell_danger_radius))

        bias_lo, bias_hi = self.dwell_bias_forward
        # A：偏置上限按安全区宽度 35% 与 60px 夹住，不为了停下横穿整台。
        bias_hi = min(bias_hi, span * DWELL_NEAR_MAX_FRAC, DWELL_NEAR_MAX_PX)
        bias_lo = min(bias_lo, bias_hi)
        gap_lo, gap_hi = self.dwell_lookahead_gap

        side = 0
        prefer_lookahead = False
        if nx is not None and nx_dist > 1.0:
            side = 1 if float(nx) > base else -1
            # B：下一动作在“身后”（与到达朝向相反）时不折返，改走 A 小步。
            if arrive_dir == 0 or side == arrive_dir:
                prefer_lookahead = True

        # A+：原地驻留概率——人落地后经常原地停一下就走，不总是再挪几步。
        # 前瞻站位时不适用（朝下一出口走是明确意图）；落点在危险区/去重冲突时
        # 也不原地。rng 采样消耗一次，测试通过 rng 序列控制。
        stay_in_place = False
        if (not prefer_lookahead and self.dwell_stay_prob > 0.0
                and self._dwell_uniform(0.0, 1.0) < self.dwell_stay_prob):
            if self._avoid_dwell_danger(base, lo, hi, hazards, radius) is not None \
                    and (last is None or abs(base - float(last)) >= min_shift - 1e-6):
                stay_in_place = True

        chosen = None
        fallback = None
        if stay_in_place:
            chosen = base
        for attempt in range(DWELL_POINT_TRIES):
            if chosen is not None:
                break
            if prefer_lookahead and attempt < DWELL_POINT_TRIES // 2:
                # B：朝下一动作锚点靠近，离触发点提前留随机余量停下。
                gap = self._dwell_uniform(gap_lo, gap_hi)
                step = max(0.0, nx_dist - gap)
                cand = base + side * step
            else:
                # A：在当前朝向（或去重换向后的另一侧）前方小步偏置。
                d = arrive_dir if arrive_dir != 0 else (
                    1 if self._dwell_uniform(0.0, 1.0) < 0.5 else -1)
                if last is not None and attempt >= DWELL_POINT_TRIES // 2:
                    d = -d
                cand = base + d * self._dwell_uniform(bias_lo, bias_hi)
            cand = min(max(cand, lo), hi)
            safe = self._avoid_dwell_danger(cand, lo, hi, hazards, radius)
            if safe is None:
                continue
            if last is not None and abs(safe - float(last)) < min_shift - 1e-6:
                if fallback is None:
                    fallback = safe
                continue
            chosen = safe
            break
        if chosen is None:
            chosen = fallback
        if chosen is None:
            # 全部采样失败（危险区过密/无空间）：退化平台中心并夹进安全区。
            chosen = min(max(center, lo), hi)
        self._dwell_last_x[int(pid)] = chosen
        return chosen

    def tick(self, observation) -> PatrolPhase:
        # V4 每帧先黄点锁位/平台追踪；随后链式推进瞬时阶段
        # （VERIFY 通过 → ARRIVED → OBSERVE → PLAN → EXECUTE），避免落地后
        # 额外空等 2 个主循环 poll_sleep；EXECUTE/POSITIONING 这类阻塞动作、
        # 等待态（VERIFY 未过/OBSERVE 冷却/驻留）与恢复态照旧在本拍结束。
        self._observe(observation)
        if not self.is_executing_async() and self._movement_stalled():
            self._enter_recover("位移停滞 3.5s，X/Y 跨度均 <12px", count_edge=False)
            return self.phase
        if self.phase == PatrolPhase.RECOVER:
            self._recover()
            return self.phase
        _arrived_once = False
        for _chain in range(4):
            if self.phase == PatrolPhase.OBSERVE:
                now = self._clock()
                # 31a：当前平台未知等待归属中，先不 PLAN/EXECUTE
                if now < self._pid_wait_until:
                    return self.phase
                # 2026-12-21：无可达未访问平台退避中，等到期再重选（防每拍空转）
                if now < float(getattr(self, "_no_reachable_until", 0.0) or 0.0):
                    return self.phase
                # 视野怪多优先：脚下有怪先清的短等待窗，清空停滞基准防 3.5s 误判
                if (self._prefer_most_mobs_enabled()
                        and now < float(getattr(self, "_local_mob_hold_until", 0.0) or 0.0)):
                    self.stall_origin = None
                    return self.phase
                # 29b：攻击优先中断冷却中；中断条件仍在则继续等（最多 INTERRUPT_WAIT_MAX_S）
                if now < self._interrupt_hold_until:
                    return self.phase
                if (now < self._interrupt_until
                        and self._priority_interrupt_active()):
                    return self.phase
                if (self._pid_wait_since is not None
                        or bool(self.observation.get("on_rope"))):
                    # 归属未知/绳上等待期的快速重试：静默进 PLAN，不重复打阶段日志
                    self.phase = PatrolPhase.PLAN
                    self.phase_at = now
                    self._phase_detail = "黄点锁位 → 平台追踪"
                else:
                    self._set_phase(PatrolPhase.PLAN, "黄点锁位 → 平台追踪")
            if self.phase == PatrolPhase.PLAN:
                self._plan()
                if self.phase == PatrolPhase.PLAN:
                    self._set_phase(PatrolPhase.EXECUTE)
            if self.phase == PatrolPhase.EXECUTE:
                self._execute()
                return self.phase
            if self.phase == PatrolPhase.VERIFY:
                self._verify()
                if self.phase == PatrolPhase.VERIFY:
                    return self.phase          # 窗口未满/等归属：下一帧再看
                if self.phase != PatrolPhase.ARRIVED:
                    return self.phase          # 失败进 RECOVER：下一拍再执行恢复
                continue                       # 通过：同拍继续 ARRIVED → 下一段
            if self.phase == PatrolPhase.ARRIVED:
                if _arrived_once:
                    return self.phase          # 同拍不重复处理到达（防显式目标原地循环刷日志）
                _arrived_once = True
                self._arrived()
                if self.phase == PatrolPhase.OBSERVE:
                    continue                   # 驻留=0：同拍直接选下一平台并执行
                return self.phase              # POSITIONING / DWELLING / RECOVER 等
            if self.phase == PatrolPhase.POSITIONING:
                self._position()
                return self.phase
            if self.phase == PatrolPhase.DWELLING:
                explicit = self.get_explicit_target()
                if explicit is None and self._clock() >= self.dwell_until:
                    self._set_phase(PatrolPhase.OBSERVE, "驻留结束，选择下一平台")
                    continue
                return self.phase
            return self.phase
        return self.phase
