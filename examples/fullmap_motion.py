"""全图巡路 · 动作执行器（对应设计文档 05 §4 MotionController）。

把 PlatformGraph 的动作边翻译成按键时序，全部用「闭环位置反馈」控制：
  - walk_to_x      地面闭环走位、30/45ms 占空比精调与攻击优先中断
  - jump_step      跑跳接力，失败且仍在源台时改原地跳
  - down_jump      六阶段下跳，时长字典可覆盖，raw Y 确认与一次补跳
  - walk_off_drop  自然下落，按落点/下落时间释放方向
  - climb_ladder   梯绳对齐、150ms 抓梯判定、100ms 爬行监控
  - jump_grab      抛物线跳抓 + 原地抓兜底；rope_side_jump 双绳侧跳
  - use_portal     同图门交互

与输入驱动解耦：只需注入 driver（key_down/key_up/tap）与 get_world_pos()。
这样可离线用 MockDriver 单测按键序列，确认无误后再对接脚本的串口/HID 转发。

离线自测：python fullmap_motion.py
"""
from __future__ import annotations

import math
import random
import threading
import time
from enum import Enum
from typing import Callable, Optional, Protocol, Tuple

# 默认键位（与项目 input_backend 的键名一致）
KEY_LEFT = "left"
KEY_RIGHT = "right"
KEY_UP = "up"
KEY_DOWN = "down"
KEY_JUMP = "alt"

WALK_TOL = 18            # 走位到位容差（px）
WALK_TIMEOUT = 3.5       # 走位超时（s）
WALK_STUCK_JUMP_S = 1.3  # P0-3：主动按方向键推墙/台阶棱时提前触发首次跳跃脱困（s）
WALK_SPEED_EST = 120.0   # 走位速度估计（px/s），超时按距离自适应用
WALK_POS_LOST_STOP_S = 0.4  # 走位中位置读数连续丢失超过该时长：立即松键退出（不盲按方向键）
EDGE_BLOCK_S = 25.0      # A3：同边连续失败≥2次后短拉黑 25s，引导 Dijkstra 自动换路
SAFE_MARGIN = 25         # 防跌落安全裕量（离平台边缘）
SAFE_MARGIN_MAX = 35     # 05 §9.2：140% 移速对应的上限


def effective_safe_margin(speed_pct: float = 100.0) -> float:
    """05 §9.2：移速越高刹车滑行越远，安全裕量按 100%→25px、140%→35px 放大。"""
    try:
        pct = float(speed_pct)
    except (TypeError, ValueError):
        pct = 100.0
    if pct <= 100.0:
        return float(SAFE_MARGIN)
    return min(float(SAFE_MARGIN_MAX), SAFE_MARGIN + (pct - 100.0) * 0.25)


def _dwell_range_pair(value, default) -> Tuple[float, float]:
    """驻留点参数区间归一化：非法值退回默认，保证 lo≤hi 且非负。"""
    try:
        lo, hi = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError, KeyError):
        lo, hi = float(default[0]), float(default[1])
    if hi < lo:
        lo, hi = hi, lo
    return max(0.0, lo), max(0.0, hi)


ALIGN_TOL = 3            # 梯子精确对齐容差（px，小地图反馈达不到，仅作参考）
EARLY_TAKEOFF_LEAD = 0.0

# ---- 全图巡路 · 驻留点拟人化（A+B：到达偏置 + 前瞻站位）----
DWELL_POINT_MODE_CENTER = "center"              # 原版：平台几何中心
DWELL_POINT_MODE_ARRIVAL_BIAS = "arrival_bias"  # A+B：到达偏置随机驻留 + 前瞻站位
DWELL_BIAS_FORWARD_PX = (10.0, 40.0)            # A：落地后朝当前朝向小步偏移范围（px）
DWELL_LOOKAHEAD_GAP_PX = (15.0, 40.0)           # B：朝下一动作触发点靠近，提前停下余量（px）
DWELL_DANGER_RADIUS_PX = 18.0                   # 危险区：梯绳/传送门/下跳触发点排除半径（px）
DWELL_REPEAT_SHIFT_PX = 20.0                    # 同平台重复访问最小错位（px）
DWELL_NEAR_MAX_FRAC = 0.35                      # A：不横穿整台，偏置上限最多占安全区宽度 35%
DWELL_NEAR_MAX_PX = 60.0                        # A：偏置距离绝对上限（px）
DWELL_MIN_SPAN_PX = 8.0                         # 安全区宽度不足则退化平台中心（px）
DWELL_POINT_TRIES = 8                           # 采样尝试次数（含危险区避让与去重）
DWELL_STAY_PROB = 0.30                          # A：原地驻留概率（落点安全/去重不冲突时）
INTERRUPT_OBSERVE_S = (1.2, 2.2)                # 攻击中断/战斗结束后的拟人化观察停顿（s）
                                                 # 审计 2026-12-19：原 (0.5,1.2) 时实测仍出现
                                                 # 同一动作边每 1s 执行→中断→重算（14:05 日志），
                                                 # 稳定期提到 ≥1.2s 才压住攻击盒边缘命中抖动

# ---- 跳跃运动学（文档 04 §4.2）----
JUMP_VY0 = -555.0        # 起跳垂直初速度（px/s）
JUMP_G = 2000.0          # 重力（px/s²）
JUMP_VX = 125.0          # 空中水平推进速度基准（px/s）
JUMP_A_PUSH = 1800.0     # 方案-1：水平起步加速度（px/s²），x(t)=½at² 用于反解抓绳时刻
JUMP_V_MAX = 125.0       # 方案-1：水平最大速度（px/s），t_acc=v_max/a_push
JUMP_RUNUP_PX = 40.0     # 助跑距离：在 takeoff 线后方这么多 px 起步（≈2.5 个小地图量化档）
JUMP_RUNUP_TIMEOUT_S = 1.2  # 助跑过线等待上限；超时按当前实位兜底起跳
AIR_GRAB_TOL = 8.0       # 方案-1：空中闭环，沿飞行方向 gap≤该值（含越过）就按 Up
ROPE_Y_TOL = 16.0        # 方案-1：y(t*) 与绳界 [y_top,y_bot] 的允许偏差（px）
FINEX_LAG_COMP_S = 0.06  # 方案-1：filt_x 外推补偿的采样滞后（s）
JUMP_MAX_AIR_S = 0.5     # 空中水平推进最多按 0.5s 计
JUMP_GRAB_MAX_AIR_S = 0.55  # 方案-1：抓绳允许到 2·apex（落地不可抓）
JUMP_TAKEOFF_DELAY_S = 0.17  # 跳参实测(2026-12-16)：按跳键→角色真正离地（垂直开始上升）的固定延迟；
                             # 延迟期间水平仍按原速度移动（水平轨迹无延迟）；实测滞空读数
                             # 0.726s = 模型 0.555s + 0.17s。垂直时刻一律用 (t − 该延迟)。
JUMP_HOLD_S = 0.06       # 跳跃键按住时长（文档未给定值，沿用原实现）
# 运行时「有效起跳窗」健康距离带（B 方案外推：原 24~64，治起跳点离绳太近）：
# 运行时在候选里挑点时要保证离绳不过近，否则 t* 太小、抓绳窗容错消失。
JUMP_GRAB_DX_PREF_MIN = 40.0
JUMP_GRAB_DX_PREF_MAX = 68.0
# 拓扑/小地图「读取角色位置」的观测滞后（秒）：2026-12-16 实测小地图读数刷新间隔
# 中位 0.087s（p10 0.063 / p90 0.16；30Hz 需求下 0.084s），加推理 ~15ms 与落盘节流
# ≤15ms；与既有 dual_layer_obs_lag_s / dual_layer_jump_lag_s 实测 0.10~0.12s 一致，取 0.115。
JUMP_OBS_LAG_S = 0.115
# 起跳点反解的观测滞后补偿（px）：读到的位置比真身晚 v·lag，所以反解出的起跳点要再离绳轴
# 远这么多（= 提前起跳）≈ 125 × 0.115 ≈ 14.4px。
JUMP_TAKEOFF_LAG_PX = JUMP_V_MAX * JUMP_OBS_LAG_S
TERMINAL_FALL_SPEED = 670.0
DUTY_PRESS_S = 0.030     # 文档 05 §4.1：精确对齐按下 30ms
DUTY_RELEASE_S = 0.045   # 文档 05 §4.1：释放 45ms
DUTY_FINE_PX = 24.0      # 30/45ms 占空比只用于最后这么近的精修段（长距离整段占空比=小碎步）
DOWN_JUMP_TIMINGS = {
    "pre_neutral_ms": 50,
    "down_prep_ms": 50,
    "jump_hold_ms": 100,
    "retry_jump_hold_ms": 100,
    "post_down_hold_ms": 200,
    "post_neutral_ms": 100,
    "wait_land_ms": 450,
}


def natural_fall_time(drop_y: float, gravity: float = JUMP_G,
                      terminal: float = TERMINAL_FALL_SPEED) -> float:
    """与 fullmap_graph 共用 04 §4.4 自然下落公式。"""
    drop_y = max(0.0, float(drop_y))
    terminal_t = terminal / gravity
    terminal_y = 0.5 * gravity * terminal_t ** 2
    if drop_y <= terminal_y:
        return math.sqrt(2.0 * drop_y / gravity)
    return terminal_t + (drop_y - terminal_y) / terminal


def jump_profile(src_y: float, dst_y: float):
    """按文档 04 §4.2 求跳跃的 (air_time, travel)；达不到目标高度返回 None。

    下降支交点为 t = (-v_y0 + sqrt(v_y0² + 2g·dy)) / g，
    空中水平推进距离 travel = v_x × min(0.5, t)。
    """
    dy = float(dst_y) - float(src_y)
    disc = JUMP_VY0 * JUMP_VY0 + 2.0 * JUMP_G * dy
    if disc < 0:
        return None
    air = (-JUMP_VY0 + math.sqrt(disc)) / JUMP_G
    return air, JUMP_VX * min(JUMP_MAX_AIR_S, air)


# 爬梯：位置反馈来自小地图，实际滞后 100~500ms（max_age_ms=600），
# 用「dx 变号即停」会直接越过梯子 50~80px，所以改成粗对齐 + 盲扫。
CLIMB_ALIGN_TOL = 30     # 粗对齐容差（px）
CLIMB_SPEED_EST = 120.0  # 走位速度估计（px/s），用于把距离换算成按键时长
CLIMB_STEP_PX = 12.0     # 扫描时每次横移的距离（px）
CLIMB_WALK_PX = 60.0     # 对齐距离超过它先连续走到 CLIMB_FINE_PX 内再脉冲精修（#12）
CLIMB_FINE_PX = 30.0     # 连续走位收尾停在这里，之后的脉冲精修交给 _align_x
CLIMB_EDGE_MARGIN = 2.0  # 普通扫描离平台边缘的安全距离（px）
CLIMB_EDGE_MARGIN_OUT = 12.0  # 梯子略微悬在边缘外时的安全距离（px，给反馈滞后留余量）
CLIMB_EDGE_TOL = 8.0     # 梯子超出平台边缘超过这个距离就判定该边不可达
CLIMB_GRAB_PRESS_S = 0.15  # 文档 05 §4.4：首次抓梯按 Up/Down 150ms 后判 is_climbing
CLIMB_GRAB_HOLD = 0.55     # 单点观察窗口：0.25s 锁 x + 8px 上升在 0.55s 内足够；原 1.0s 每点傻站太久
CLIMB_GRAB_X_TOL = 6.0   # is_climbing 的「黄点 X 锁死」容差（px）
# 跳抓「真吸附」判据（2026-12-16 重做）：宿主 locator["on_rope"] 是纯几何（|x−绳轴|≤10 且
# 脚底在绳段内），飞过绳轴也为 True，不能当抓上绳的证据；只认真实攀爬轨迹：
ROPE_ATTACH_X_TOL = 12.0   # 黄点 x 锁在绳轴 ±该值内（含 16px 量化读数 320 vs 309=11）
ROPE_ATTACH_LOCK_S = 0.25  # 连续贴轴至少这么久（125px/s 飞行穿过 ±12px 最多 0.19s）
ROPE_ATTACH_Y_PX = 8.0     # 锁定期内按住上键 y 至少上升这么多（真的往上爬）
CLIMB_CLIMB_MAX_S = 8.0  # 抓住后持续爬行的最长时长（s）
CLIMB_STALL_S = 0.4      # 05 §4.4 确认动过后停滞视作到绳端；2026-12-20 1.2→0.4（绳顶不长时间定格）
CLIMB_MID_STALL_S = 1.2  # 绳中段（远低于目标台面且仍在攀爬态）的停滞容忍，防 16px 量化抖动半路松 Up
CLIMB_STUCK_S = 1.2      # 优化：抓住后从未产生 Y 进度，1.2s 判卡死（原 2.0s）
FORCE_DROP_MAX = 4       # 单次恢复最多连续下跳层数（原 8；2026-12-20 降到 4 防连续同动作机械连按）
CLIMB_POLL_S = 0.04      # 优化：爬行监控每 40ms 读取位置，减少到顶松键滞后（原 100ms）
CLIMB_TOP_TAP_S = 0.10   # 梯顶翻越：轻点方向键时长（s）
CLIMB_TOP_JUMP_S = 0.06  # 梯顶翻越：轻点跳跃键时长（s）
# 2026-12-21：抓绳/爬绳关键阶段（起跳→吸附→到顶）——执行期间禁止「攻击优先」打断：
# 实测走位去起跳点被攻击中断、抓上绳后被战斗接管带走 → 掉回原台 → VERIFY 失败 →
# 6 次后平台被标动态/不可信移出目标池 → 只剩 1 个目标 → DWELLING 驻留停摆。
ROPE_CRITICAL_ACTIONS = ("JUMP_GRAB", "CLIMB_UP", "CLIMB_DOWN",
                         "JUMP_ROPE_LEFT", "JUMP_ROPE_RIGHT")
DANGER_MOTION_ACTIONS = (
    "JUMP_GRAB", "CLIMB_UP", "CLIMB_DOWN", "JUMP_ROPE_LEFT", "JUMP_ROPE_RIGHT",
    "JUMP_LEFT", "JUMP_RIGHT", "JUMP_UP", "JUMP_LEFT_LONG_DROP", "JUMP_RIGHT_LONG_DROP",
    "DOWN_JUMP", "WALK_LEFT_DROP", "WALK_RIGHT_DROP", "PORTAL",
)
LAND_PROTECT_S = 0.35    # 落地/到台保护期（s），期间屏蔽打怪中断
# 2026-12-17 29a：V5「意外平台」稳定 + 贴面门槛（防下落途中被 y 容差带误归）
V5_FIT_Y_TOL = 30.0      # 黄点 y 与被归属平台面（面 y−45）最大差：≤30 才算真的站/落在该台上
V5_STABLE_S = 0.12       # 同一意外 pid 连续这么久才判掉层（飞过/下落擦过不算）
# 2026-12-17 29b：攻击优先中断冷却（防同秒 PLAN→EXECUTE→瞬断风暴 11~16 次）
INTERRUPT_COOLDOWN_S = 0.35   # 中断后重规划的下限（防同帧 PLAN→EXECUTE→瞬断反复）；
                              # 真正的稳定期由 INTERRUPT_OBSERVE_S 随机观察停顿承担，
                              # 下限只在其被配成 (0,0) 时才单独生效
INTERRUPT_WAIT_MAX_S = 1.0    # 中断条件仍在时最多等这么久，之后照常重试（#5：2.0→1.0）
INTERRUPT_EDGE_BLOCK_N = 3    # 同一条边在时间窗内被攻击中断次数 → 短拉黑
INTERRUPT_EDGE_BLOCK_S = 10.0 # 被反复中断的边短拉黑时长（s）
INTERRUPT_EDGE_WINDOW_S = 20.0  # 中断计数时间窗（s）：只统计最近 20s 内的中断，
                                # 2026-12-20 审计——原来累计全生命周期不衰减，偶发
                                # 中断也会把边慢慢锁死（实测 569 次拉黑，P14 全黑）
# 2026-12-17 31a：当前平台未知时先等归属，不推恢复等级（防启动 PNone 三级连发）
PID_UNKNOWN_WAIT_S = 0.05    # 未知时每轮等待间隔（s）：主循环 ~25Hz，0.05 让归属一刷新
                             # 就重试（原 1.0s 每次归属抖动都整秒站桩，2026-12-20 改）；
                             # 等待期走静默重试（_pid_wait_logged），不再刷 PLAN↔OBSERVE 日志
PID_UNKNOWN_RECOVER_S = 3.0  # 连续未知超过这么久才走恢复
# 2026-12-21：无可达未访问平台后的重选退避（s）。之前每拍 PLAN→RECOVER（三级
# 「无下层边跳过强制下跳」）→OBSERVE 空转：该分支 count_edge=False 不计失败，
# 三级分支跳过下跳又不重置 recovery_level，实测 09:58~10:25 刷出 2721 条
# 「无可达未访问平台」日志（10:24 同一秒几十条）。退避期内不再重规划并重置等级。
NO_REACHABLE_BACKOFF_S = 3.0
ROPE_STUCK_S = 2.0           # 优化：非执行态连续挂在绳上 2.0s 即触发脱困（原 5.0s）
ROPE_SNAP_X_TOL = 32.0       # 2026-12-20：宽松「挂绳」x 容差（世界px）。
                             # 宿主 on_rope 用 10px（小于 16px 量化误差）：实测挂绳时
                             # world_x=665 vs 绳轴 687 差 22px 被判成「平台未知」，FSM
                             # 进等待归属死循环；脚本侧用本容差兜底识别「在绳上」。
# 2026-12-17 #37：VERIFY 延窗——动作已见 landing_seen，但 pid 归属仍停在源台（归属刷新
# 滞后，P15→P13 实测），延窗再等 pid 刷新，别 0.3s 就判失败触发安全位拉回。
VERIFY_LANDING_EXTEND_S = 0.5


class MotionDriver(Protocol):
    """输入驱动需提供的最小接口。"""
    def key_down(self, key: str) -> None: ...
    def key_up(self, key: str) -> None: ...
    def tap(self, key: str, duration: float) -> None: ...
    def swap_direction(self, key: str) -> None: ...


class MotionController:
    def __init__(self, driver,
                 get_world_pos: Callable[[], Optional[Tuple[float, float]]],
                 log: Optional[Callable[[str], None]] = None,
                 jump_key: str = KEY_JUMP,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 get_is_climbing: Optional[Callable[[], bool]] = None,
                 humanize_hold: Optional[Callable[[float], float]] = None,
                 get_platform_id: Optional[Callable[[], Optional[int]]] = None,
                 get_snapped_pos: Optional[Callable[[], Optional[tuple]]] = None,
                 get_blocked_pids: Optional[Callable[[], object]] = None,
                 get_quantum: Optional[Callable[[], float]] = None,
                 get_fine_x: Optional[Callable[[], Optional[float]]] = None,
                 get_fine_vx: Optional[Callable[[], Optional[float]]] = None,
                 get_world_scale: Optional[Callable[[], Optional[tuple]]] = None,
                 walk_sampler: Optional[Callable[[int], None]] = None):
        self.driver = driver
        # 标定采样回调：walk_to_x 是阻塞执行的，主 tick 在动作期间完全采不到样
        # （实测 5 分钟里走路时段 CSV 一行都没有），必须由走位循环按真实按键补样。
        # 入参为当前真实按住的方向（+1 右 / -1 左 / 0 松键），只读不写按键。
        self.walk_sampler = walk_sampler
        self.get_world_pos = get_world_pos
        self.get_fine_x = get_fine_x      # 方案-1：区间卡尔曼连续 x（filt_x）
        self.get_fine_vx = get_fine_vx    # 方案-1：区间卡尔曼连续 vx
        self.get_world_scale = get_world_scale   # 面板→世界比例 (sx, sy)
        self._fine_anchor = None          # (world_x, filt_x)：量化读数变化即重置
        self._fine_v = 0.0                # 观察-9：差分自估的横向速度（px/s）
        self._fine_last = None            # (wx, t)：上一帧世界坐标采样
        self.log = log or (lambda *_a: None)
        self.jump_key = jump_key
        self._raw_sleep = sleep
        self._clock = clock
        self._cancel_event = threading.Event()
        self._fine_lock = threading.RLock()
        self.get_is_climbing = get_is_climbing
        self.get_visual_climbing: Optional[Callable[[], Optional[bool]]] = None
        self.humanize_hold = humanize_hold
        self.get_platform_id = get_platform_id
        # 宿主 locator 的 snapped_pos（平台面 y−45）：29a 用来判「黄点是否真贴在被归属台上」
        self.get_snapped_pos = get_snapped_pos
        # 拉黑平台（宿主「拉黑平台」）：V5 遇到它们直接忽略，不判意外平台/不触发重算
        self.get_blocked_pids = get_blocked_pids
        self._v5_cand = None              # (pid, 首次见到时间)：V5 稳定门槛
        # 小地图量化刻度（世界px / 画布px）。16px 这类小图上，坐标只能整档跳，
        # 文档 f36 的规则是「区间内绝不回调档心，越界瞬间重锚」——容差必须按
        # 量化放宽，否则会左右点动成小碎步（见 2026-12-15 爬绳定位实测）。
        self.get_quantum = get_quantum
        self._active_edge = None
        self.last_stuck_reason = ""
        self.run_jump_fallback_enabled = True
        self.run_jump_grab_fallback_enabled = True
        # 攻击优先中断：返回 True 时立即刹车让行攻击
        self.priority_interrupt_checker: Optional[Callable[[], bool]] = None
        # 2026-12-21：抓绳/爬绳（ROPE_CRITICAL_ACTIONS）执行中为 True；
        # 外层 _fullmap_priority_interrupt 据此对「攻击让行」返回 False（jc/人工仍放行）。
        self.rope_critical = False
        self.land_protect_until = 0.0
        self.last_walk_priority_interrupted = False
        # early_takeoff 命中时 walk_to_x 会保持方向键交给跑跳，调用方需要知道
        # 残留的是哪个方向（与跳跃方向相反时必须先松键，否则双方向同按）。
        self.last_walk_dir = None
        self.last_execution = {}
        # 05 §9.2：当前装备移速百分比，只用于放大防跌落安全裕量。
        self.speed_pct = 100.0
        # 非阻塞取消标志：cancel_async() 置位后所有阻塞睡眠与轮询 10~30ms 内立刻唤醒退出
        self._cancel_requested = False

    # ---------------- 基础 ----------------
    def _sleep(self, seconds: float) -> None:
        """可被 request_cancel() 立即唤醒的睡眠（P2-B1）。"""
        dur = max(0.0, float(seconds))
        if dur <= 0.0 or self._cancel_requested or self._cancel_event.is_set():
            return
        if self._raw_sleep is time.sleep:
            self._cancel_event.wait(dur)
            return
        # 外部注入了自定义 sleep（例如脚本可中断 sleep 或测试假时钟）：
        # 对长睡眠切段检查 _cancel_requested，防止后台动作线程睡过头变成孤儿。
        step = 0.02
        if dur <= step or getattr(self._clock, "__module__", "") != "time":
            self._raw_sleep(dur)
            return
        end = self._clock() + dur
        while True:
            if self._cancel_requested or self._cancel_event.is_set():
                return
            left = end - self._clock()
            if left <= 0.0:
                return
            self._raw_sleep(min(left, step))

    def request_cancel(self) -> None:
        self._cancel_requested = True
        self._cancel_event.set()
        self.stop()

    def clear_cancel(self) -> None:
        self._cancel_requested = False
        self._cancel_event.clear()

    def is_canceled(self) -> bool:
        return bool(self._cancel_requested or self._cancel_event.is_set())

    def reset_motion_cache(self) -> None:
        """P2-H7: 瞬移/切图后清空速度与精细位置锚点，避免旧帧外推拉回。"""
        with self._fine_lock:
            self._fine_anchor = None
            self._fine_v = 0.0
            self._fine_last = None
        self._v5_cand = None

    def _blocked_pids(self) -> set:
        """拉黑平台（宿主「拉黑平台」）：V5 遇到它们直接忽略，不当作意外平台。"""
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

    def _quantum(self) -> float:
        """小地图量化刻度（世界px/画布px）；未知或异常时返回 0（=按原容差）。"""
        if self.get_quantum is None:
            return 0.0
        try:
            q = float(self.get_quantum() or 0.0)
        except Exception:      # noqa: BLE001 - 量化值只影响容差放宽
            return 0.0
        return q if q > 0.0 and q == q else 0.0

    def _safe_key_up(self, *keys: str) -> None:
        """逐键释放：单键抛错不阻断其余按键松开。"""
        for k in keys:
            if not k:
                continue
            try:
                self.driver.key_up(k)
            except Exception:
                pass

    def stop(self) -> None:
        self._safe_key_up(KEY_LEFT, KEY_RIGHT, KEY_UP, KEY_DOWN, self.jump_key)

    def _sleep_hold(self, seconds: float) -> float:
        """键鼠动作时长统一走宿主采样；反馈轮询/安全松键不经过这里。"""
        if self._cancel_requested or self._cancel_event.is_set():
            return 0.0
        base = max(0.0, float(seconds))
        duration = (self.humanize_hold(base)
                    if self.humanize_hold is not None else base)
        duration = max(0.0, float(duration))
        self._sleep(duration)
        return duration

    def is_combat_blocked(self) -> bool:
        """危险位移期（跳跃/爬绳/下跳/传送）或落地保护期内，严格屏蔽打怪中断。"""
        if self.rope_critical:
            return True
        return self._clock() < float(getattr(self, "land_protect_until", 0.0))

    def _walk_interrupted(self) -> bool:
        if self._cancel_requested:
            self.stop()
            return True
        if self.is_combat_blocked():
            return False
        if not (self.priority_interrupt_checker and self.priority_interrupt_checker()):
            return False
        self.stop()
        self.last_walk_priority_interrupted = True
        self.log("⚔️ [攻击优先中断] 停止走位，让行攻击")
        return True

    def _walk_sleep(self, seconds: float, humanize: bool = False) -> bool:
        """走位等待按 10ms 切片；保持时长只采样一次，中断时立即松键。"""
        base = max(0.0, float(seconds))
        duration = (self.humanize_hold(base)
                    if humanize and self.humanize_hold is not None else base)
        deadline = self._clock() + max(0.0, float(duration))
        while True:
            if self._walk_interrupted():
                return False
            remaining = deadline - self._clock()
            if remaining <= 1e-9:
                return True
            self._sleep(min(0.01, remaining))

    def _key_down(self, key: str, react: bool = True) -> None:
        """按下方向键；driver 支持时透传 react（False=续按，跳过起步反应延迟）。(#11)"""
        if (not react) and getattr(self.driver, "supports_react_kw", False):
            try:
                self.driver.key_down(key, react=False)
                return
            except TypeError:
                pass
        self.driver.key_down(key)

    def note_arrival(self) -> None:
        """FSM 到达目标平台：给 driver 叠一个「落地续跑」窗口（#1）。

        窗口内从静止起步用短反应延迟（fullmap_resume_start_ms），
        不再每次落地都站 80~240ms 的 human_move_start_ms。
        """
        arm = getattr(self.driver, "arm_resume", None)
        if not callable(arm):
            return
        try:
            arm(0.8)
        except Exception:
            pass

    def _pos(self):
        try:
            p = self.get_world_pos()
            return (float(p[0]), float(p[1])) if p else None
        except Exception:
            return None

    def _sample_walk(self, press_dir, phase: str = "walk") -> None:
        """把本拍真实按住的方向交给标定采样；采样异常绝不影响动作。

        phase="walk" 走地面标定（进卡尔曼）；其余相位（pre/jump/air/up/attach）
        只写空中观测 CSV，不进滤波器，避免空中动力学污染地面标定。
        """
        cb = self.walk_sampler
        if cb is None:
            return
        direction = 1 if press_dir == KEY_RIGHT else (
            -1 if press_dir == KEY_LEFT else 0)
        try:
            cb(direction, phase)
        except Exception:
            pass

    def _sample_air(self, phase: str = "air") -> None:
        """空中观测采样：方向取**驱动器当前真实按住**的键，而不是计划方向。"""
        d = getattr(self.driver, "direction", 0)
        key = KEY_RIGHT if d > 0 else (KEY_LEFT if d < 0 else None)
        self._sample_walk(key, phase)

    def _fine_x(self, pos=None):
        """方案-1（视频 f36）：量化读数 + 卡尔曼连续推演合成连续世界 x。

        做法（锚点 + 增量换算）：
          1) 量化读数 world_x 每变一次（16px 一档）就重置锚点 (world_x, filt_x)；
          2) 两次量化之间，用卡尔曼连续值 filt_x 的**增量**换算成世界增量补进来，
             即 fine = world_x + (filt_x − anchor_filt) / world_scale_x；
          3) 被击退/传送越界时卡尔曼自己 reanchor，锚点随之重置。
        filt_x / world_scale 拿不到时退回"相邻帧差分估速 + 滞后外推"。
        """
        pos = self._pos() if pos is None else pos
        if pos is None:
            return None
        wx = float(pos[0])
        fine = None
        if self.get_fine_x is not None:
            try:
                v = self.get_fine_x()
                fine = float(v) if v is not None else None
            except Exception:
                fine = None
        scale = None
        if self.get_world_scale is not None:
            try:
                sc = self.get_world_scale()
                if sc is not None:
                    scale = float(sc[0])
            except Exception:
                scale = None
        if fine is not None and scale and scale > 1e-6:
            with self._fine_lock:
                self._fine_is_continuous = True
                # 视频 1:00~1:29「绿色 16px 区间内，绝不回拉格心」：连续值直接换算成
                # 世界坐标，不再以量化值为基准逐档对齐——旧写法每次 world_x 跳档就把
                # fine 拽回新格心（delta 归零），等于每 16px 抹掉一次亚格精度。
                anchor = self._fine_anchor
                if anchor is None:
                    # 首次标定「连续值 → 世界」的固定偏移
                    self._fine_anchor = (wx, fine, wx - fine / scale)
                    anchor = self._fine_anchor
                est = fine / scale + anchor[2]
                # 越界/击退/传送：连续估计与量化读数彻底脱节才重锚
                # （对应视频「被击退越界则瞬间重锚」）
                if abs(est - wx) > 24.0:
                    self._fine_anchor = (wx, fine, wx - fine / scale)
                    return wx
                return est
        # 回退：相邻帧世界坐标差分估速 + 滞后外推
        now = self._clock()
        with self._fine_lock:
            self._fine_is_continuous = False
            last = getattr(self, "_fine_last", None)
            if last is not None:
                dt = now - last[1]
                if 1e-3 < dt <= 0.5:
                    v = (wx - last[0]) / dt
                    if abs(v) <= 220.0:
                        self._fine_v = v
            self._fine_last = (wx, now)
            return wx + self._fine_v * FINEX_LAG_COMP_S

    def _rope_bounds(self, edge):
        """方案-1：取绳的竖直界 [y_top, y_bot]；老缓存没有该字段时回退查 graph.ladders。"""
        top = getattr(edge, "rope_y_top", None)
        bot = getattr(edge, "rope_y_bot", None)
        if top is not None and bot is not None:
            return float(top), float(bot)
        lid = getattr(edge, "ladder_id", None)
        ladders = getattr(getattr(self, "graph", None), "ladders", None) or []
        for ld in ladders:
            if lid is not None and getattr(ld, "id", None) == lid:
                try:
                    return float(ld.y1), float(ld.y2)
                except Exception:
                    return None
        return None

    def _mark_evidence(self, key: str, value=True) -> None:
        if isinstance(self.last_execution, dict):
            self.last_execution[key] = value

    def _external_climbing(self) -> bool:
        if self.get_is_climbing is None:
            return False
        try:
            climbing = bool(self.get_is_climbing())
            if climbing:
                self._mark_evidence("rope_seen")
            return climbing
        except Exception:
            return False

    def _unexpected_platform(self, on_rope_climb: bool = False) -> bool:
        """V5：执行中掉到非源/目标平台，立即中断，不等动作总超时。

        29a（2026-12-17）：加「稳定 + 贴面」门槛——下落/跳跃途中黄点穿过别的平台
        y 容差带（宿主 node_at y_tol=90）会被瞬时归到该平台（实测 P14→P19 下落途中
        world y=186 被归 P13，而 P13 面 y=155 → snapped y=110，差 76px），直接
        触发 V5 导致 18 次误判。现在要求：同一意外 pid 连续 ≥V5_STABLE_S，
        且黄点 y 真正贴在平台面上（|world_y − expected_y| ≤ V5_FIT_Y_TOL）才判 V5。
        2027-01-02：在绳上时宿主 snapped_pos[1] 会被覆写成 world_y（差值恒 0，击穿
        贴面门槛；101030101 R12 贴着 P34/P32 接缝爬升时距顶 74px 就误判 P34 松 Up）。
        现改：1）爬绳循环内若仍在攀爬态直接不判 V5；2）优先用 graph.nodes[pid] 真实
        台面 y 算贴面距离，未绑 graph 时再退回 snapped_pos[1]。
        """
        edge = self._active_edge
        if edge is None or self.get_platform_id is None:
            return False
        if on_rope_climb and self._external_climbing():
            self._v5_cand = None
            return False
        try:
            pid = self.get_platform_id()
            if pid is None:
                self._v5_cand = None
                return False
            pid = int(pid)
        except (TypeError, ValueError, RuntimeError):
            return False
        if pid in (int(edge.from_id), int(edge.to_id)):
            self._v5_cand = None
            return False
        if pid in self._blocked_pids():
            # 拉黑平台（2026-12-20）：用户口径「不把它当平台处理、路过没事」——
            # 归属到拉黑平台时直接忽略，不判 V5、不打断动作、不触发重算
            self._v5_cand = None
            return False
        pos = self._pos()
        expected_y = None
        graph = getattr(self, "graph", None)
        if pos is not None and graph is not None:
            try:
                _nd = (getattr(graph, "nodes", None) or {}).get(pid)
                if _nd is not None:
                    expected_y = float(_nd.surface_y_at(float(pos[0]))) - 45.0
            except Exception:
                expected_y = None
        if expected_y is not None or self.get_snapped_pos is not None:
            if expected_y is None:
                try:
                    snapped = self.get_snapped_pos()
                except Exception:
                    snapped = None
                if not pos or not snapped or len(snapped) < 2:
                    self._v5_cand = None
                    return False
                expected_y = float(snapped[1])
            elif not pos:
                self._v5_cand = None
                return False
            # 贴面：黄点 y 真正贴在被归属平台面（面 y − 45）
            if abs(float(pos[1]) - expected_y) > V5_FIT_Y_TOL:
                self._v5_cand = None
                return False
            now = self._clock()
            cand = self._v5_cand
            if cand is None or int(cand[0]) != pid:
                self._v5_cand = (pid, now)
                return False
            if now - float(cand[1]) + 1e-9 < V5_STABLE_S:
                return False
        self._v5_cand = None
        self._mark_evidence("unexpected_platform", pid)
        self.last_stuck_reason = "掉层/落点不符 P%s" % pid
        self.log("⚠️ [立即重算] 执行 P%d→P%d 时观察到意外平台 P%d"
                 % (edge.from_id, edge.to_id, pid))
        return True

    def micro_unstuck(self, direction: Optional[str] = None,
                      force_combo: bool = False) -> None:
        """05 §6.2 第一级：微动作脱困（#15：模板/时长/方向随机化，避免固定「反向0.4s+跳」）。

        direction 给定时优先用它（FSM 传朝平台中心的安全侧，防随机往台沿退）；
        模板在「原地跳」「反向短步」「反向短步+跳」里随机，时长 0.25~0.55s 随机，
        跳跃后的间隔也随机，不再每次失败都跳同一套固定动作。
        force_combo=True：固定做「方向键 + 跳」（绳上脱困用，2026-12-20 用户实测可行）。
        """
        key = direction if direction in (KEY_LEFT, KEY_RIGHT) else random.choice(
            [KEY_LEFT, KEY_RIGHT])
        self.last_walk_priority_interrupted = False
        if self.priority_interrupt_checker and self.priority_interrupt_checker():
            self.stop()
            self.last_walk_priority_interrupted = True
            return
        if force_combo:
            # 绳上脱困必须「方向键 + 跳」同时按住：先松方向键再单按跳在绳上无效
            try:
                self.driver.swap_direction(key)
                self._sleep_hold(0.04)
                self.driver.key_down(self.jump_key)
                self._sleep_hold(JUMP_HOLD_S)
                self.driver.key_up(self.jump_key)
                self._sleep_hold(0.08)
            finally:
                self.driver.key_up(self.jump_key)
                self.driver.key_up(key)
            self._sleep(random.uniform(0.12, 0.28))
            self.log("· [恢复1] 微动作脱困：%s + 跳跃（同时按住）" % key)
            return
        _dur = random.uniform(0.25, 0.55)
        _roll = random.random()
        _do_step = _roll < 0.80       # 80%：反向短步（20%：纯原地跳）
        _do_jump = _roll >= 0.35      # 65%：跟跳（35% 只走不跳）
        if _do_step:
            self.driver.tap(key, _dur)
            if self.priority_interrupt_checker and self.priority_interrupt_checker():
                self.stop()
                self.last_walk_priority_interrupted = True
                return
        if _do_jump:
            self.driver.tap(self.jump_key, JUMP_HOLD_S)
            self._sleep(random.uniform(0.12, 0.28))
        self.log("· [恢复1] 微动作脱困：%s" % (
            ("%s %.2fs" % (key, _dur) if _do_step else "原地")
            + (" + 跳跃" if _do_jump else "")))

    def force_drop_to_bottom(self) -> int:
        """05 §6.2 第三级：连续 Down+Jump；无下落证据时认为已到底。

        #15：每次之间随机停 0.15~0.35s（避免固定节拍连按），上限 FORCE_DROP_MAX 已降到 4。
        """
        count = 0
        for _i in range(FORCE_DROP_MAX):
            if _i > 0:
                self._sleep(random.uniform(0.15, 0.35))
            if not self.down_jump(retry_enabled=False):
                break
            count += 1
        self.log("· [恢复3] 强制下跳重置，确认下落 %d 次" % count)
        return count

    # ---------------- 闭环走位 ----------------
    def walk_to_x(self, target_x: float, tolerance: float = WALK_TOL,
                  timeout_sec: float = WALK_TIMEOUT,
                  platform_bounds: Optional[Tuple[float, float]] = None,
                  safe_margin: Optional[float] = None,
                  early_takeoff_x: Optional[float] = None,
                  speed_scale: float = 1.0,
                  arrive_jitter_px: float = 0.0) -> bool:
        """闭环地面走位到 target_x。

        - platform_bounds=(x_min,x_max) 时，刹车边界被夹在安全裕量内，防跌落。
        - early_takeoff_x 给定时，到达该线立即返回 True 并保持方向键（接力跑跳）。
        - speed_scale<=0.5 时使用文档 30ms 按 / 45ms 放的占空比，抑制 ±3px 对齐超调。
        - arrive_jitter_px>0 时目标点加 ±该值随机抖动（只给驻留/战斗站位等“停点”用，
          起跳/触发点保持精确，避免影响跳跃抛物线）。
        - 每 10ms 检查一次攻击优先中断回调，包括 30/45ms 占空比等待。
        """
        self.last_walk_priority_interrupted = False
        self.last_walk_dir = None
        _prev_rope_critical = self.rope_critical
        self.rope_critical = False
        try:
            return self._walk_to_x_body(
                target_x, tolerance=tolerance, timeout_sec=timeout_sec,
                platform_bounds=platform_bounds, safe_margin=safe_margin,
                speed_scale=speed_scale, arrive_jitter_px=arrive_jitter_px,
                early_takeoff_x=early_takeoff_x,
                _restore_rope_critical=_prev_rope_critical)
        except BaseException:
            self.stop()
            raise
        finally:
            self.rope_critical = _prev_rope_critical

    def _walk_to_x_body(self, target_x: float, tolerance: float = WALK_TOL,
                        timeout_sec: float = WALK_TIMEOUT,
                        platform_bounds: Optional[Tuple[float, float]] = None,
                        safe_margin: Optional[float] = None,
                        speed_scale: float = 1.0,
                        arrive_jitter_px: float = 0.0,
                        early_takeoff_x: Optional[float] = None,
                        _restore_rope_critical: bool = False) -> bool:
        if safe_margin is None:
            safe_margin = effective_safe_margin(self.speed_pct)
        _clamp_bounds = None
        if platform_bounds:
            lo = platform_bounds[0] + safe_margin
            hi = platform_bounds[1] - safe_margin
            if hi > lo:
                _clamp_bounds = (lo, hi)
                target_x = min(max(target_x, lo), hi)
        # 量化放宽（文档 f36）：16px 小地图上 |dx|≤3 永远不成立，控制器会左点右点
        # 变成"小碎步"。档内绝不回调，只要求落进 ±0.7 档。
        _q = self._quantum()
        if _q > 4.0:
            tolerance = max(float(tolerance), _q * 0.7)
        if arrive_jitter_px and float(arrive_jitter_px) > 0.0:
            _j = abs(float(arrive_jitter_px))
            target_x = float(target_x) + random.uniform(-_j, _j)
            if _clamp_bounds is not None:
                target_x = min(max(target_x, _clamp_bounds[0]), _clamp_bounds[1])
        t0 = self._clock()
        self._stat_t0 = t0
        deadline = t0 + max(0.0, float(timeout_sec))
        # BUG-14：超时改为按距离自适应——固定 3.5s 对 588px 的长距离走位必超时
        # （实测 16:39 x=1700 目标=2288）。速度按下限 120px/s 估，留 1.6 倍余量。
        _start_pos = self._pos()
        start_x = float(_start_pos[0]) if _start_pos is not None else None
        if start_x is not None:
            _need = abs(float(target_x) - start_x)
            _adaptive = _need / WALK_SPEED_EST * 1.6 + 1.0
            if _adaptive > float(timeout_sec):
                deadline = t0 + _adaptive
        press_dir = None
        prev_dx = None
        prev_x = None
        still_origin = None
        lost_since = None
        escaped = False
        # 提前松键（#10）：连续位置模式下按估速提前 lead=v·lead_s+2px 松键，
        # 让角色自然滑到目标线附近，而不是冲过目标线才一刀砍停（原地急停像机器）。
        _lead_s = random.uniform(0.04, 0.09)
        _lead_used = False
        _coast_until = None
        _speed_est = 0.0
        _prev_xc = None
        _prev_tc = None
        _last_move_tc = None
        _duty_last_dir = None   # 占空比刚松开的键：下一拍续按跳过起步反应延迟（#11）
        walk_sign = 0
        if start_x is not None:
            walk_sign = 1 if target_x > start_x else (-1 if target_x < start_x else 0)
        period = 0.01
        # 超时判定放在循环体内（停滞判定之后）：当 timeout 与 3.5s 停滞阈值相等时，
        # 放在 while 条件上会让脱困分支永远来不及触发（实测 40000 P15 卡死）。
        while True:
            if self._walk_interrupted():
                return False
            if self._unexpected_platform():
                self.stop()
                return False
            self._sample_walk(press_dir)
            pos = self._pos()
            if pos is None:
                # 位置读数丢失：超时判定改在循环体内后必须在这里补一次，
                # 否则 world_pos 长期为 None 会无限空转；但不能一直按着原方向键
                # 盲走（小地图丢帧时角色会踩空/冲出台沿），连续丢 ≥WALK_POS_LOST_STOP_S
                # 就松键退出，交上层按最新读数重规划。
                _now_lost = self._clock()
                if lost_since is None:
                    lost_since = _now_lost
                elif _now_lost - lost_since >= WALK_POS_LOST_STOP_S:
                    self.stop()
                    self.last_stuck_reason = "位置读数丢失%.1fs" % (_now_lost - lost_since)
                    self.log("⚠️ [走位] 位置读数丢失 %.2fs → 松键退出（不盲走）"
                             % (_now_lost - lost_since))
                    return False
                if _now_lost >= deadline:
                    break
                if not self._walk_sleep(period):
                    return False
                continue
            lost_since = None
            x = pos[0]
            # 助跑接力起跳最后 24px 冲刺窗：提前恢复 rope_critical，防止主线程在离地瞬间异步取消卡空
            if (_restore_rope_critical and early_takeoff_x is not None
                    and abs(x - float(early_takeoff_x)) <= 24.0):
                self.rope_critical = True
            # 视频 1:00~1:29：使用区间卡尔曼连续位置；到达或越过目标线即停，
            # 不用固定距离容差，也不在区间内回拉量化格心。
            xq = x
            _fx = self._fine_x(pos)
            if _fx is not None and getattr(self, "_fine_is_continuous", False):
                x = _fx
                if walk_sign == 0:
                    walk_sign = 1 if target_x > x else -1
                _now_c = self._clock()
                if (early_takeoff_x is not None and press_dir is not None
                        and ((press_dir == KEY_RIGHT
                              and float(early_takeoff_x) <= float(target_x) + 1e-6
                              and x >= early_takeoff_x)
                             or (press_dir == KEY_LEFT
                                 and float(early_takeoff_x) >= float(target_x) - 1e-6
                                 and x <= early_takeoff_x))):
                    self.last_walk_dir = press_dir    # 连续模式下同样保持方向键接力跑跳
                    return True
                if (x - target_x) * walk_sign >= 0:
                    self.stop()
                    return True
                # 估速（沿行进方向，px/s）：连续位置差分 + EMA 平滑
                if (_prev_xc is not None and _now_c > _prev_tc
                        and _now_c - _prev_tc <= 0.25):
                    _vc = (x - _prev_xc) / (_now_c - _prev_tc) * walk_sign
                    if _vc > 5.0:
                        _vc_c = min(_vc, 400.0)
                        _speed_est = (0.6 * _speed_est + 0.4 * _vc_c
                                      if _speed_est > 0.0 else _vc_c)
                        _last_move_tc = _now_c
                    else:
                        _speed_est *= 0.8
                _prev_xc, _prev_tc = x, _now_c
                tol_eff = None
                # 提前松键：按压着方向时的估速，预测松键后再滑 v·lead_s + 2px，
                # 剩余距离进入该范围就先松键，等滑行把最后一小段走完。
                if (early_takeoff_x is None and not _lead_used
                        and press_dir is not None and _coast_until is None
                        and _speed_est > 10.0 and _last_move_tc is not None
                        and _now_c - _last_move_tc <= 0.15):
                    _rem = (target_x - x) * walk_sign
                    if _rem <= _speed_est * _lead_s + 2.0:
                        self.driver.key_up(press_dir)
                        press_dir = None
                        _lead_used = True
                        _coast_until = _now_c + 0.12
                if _coast_until is not None and _now_c >= _coast_until:
                    # 滑行 0.12s 后若已落入 12px 容差内直接判到位，不再补一次小碎步；
                    # 否则恢复按键继续走完。
                    if abs(target_x - x) <= max(12.0, float(tolerance)):
                        self.stop()
                        return True
                    _coast_until = None
                    prev_dx = None
                    _prev_xc = None
                    _prev_tc = None
                    _arm = getattr(self.driver, "arm_resume", None)
                    if callable(_arm):
                        try:
                            _arm(0.2)
                        except Exception:
                            pass
            else:
                tol_eff = tolerance
            if early_takeoff_x is not None and press_dir is not None:
                if (press_dir == KEY_RIGHT
                        and float(early_takeoff_x) <= float(target_x) + 1e-6
                        and x >= early_takeoff_x) or \
                   (press_dir == KEY_LEFT
                        and float(early_takeoff_x) >= float(target_x) - 1e-6
                        and x <= early_takeoff_x):
                    self.last_walk_dir = press_dir    # 保持方向键，交给跑跳
                    return True
            dx = target_x - x
            if tol_eff is not None and abs(dx) <= tol_eff:
                self.stop()
                return True
            # 05 §4.1 外力位移诊断：被怪撞/被推时 raw X 会朝反方向跨格跳变。
            # 只清掉方向预期并重算剩余距离，绝不把它当"已到位/已跨越"证据，
            # 也不因此清零失败计数（那不是边执行失败）。
            if prev_x is not None and press_dir is not None:
                pushed_back = ((press_dir == KEY_RIGHT and xq < prev_x)
                               or (press_dir == KEY_LEFT and xq > prev_x))
                if pushed_back and abs(xq - prev_x) >= max(12.0, self._quantum() * 1.5):
                    # 只登记证据并丢弃旧方向预期；剩余距离下一拍重算。
                    # 不动 still_origin，避免把真实卡死状态刷新掉。
                    self._mark_evidence("external_push")
                    prev_dx = None
            prev_x = xq
            # 越过目标（读数步长大于容差时会跳过目标点）：dx 变号即停。
            # 但读数跳变也会造成变号：真实跨越时新的 |dx| 必然很小（一次采样
            # 最多走 ~4px），若 |dx| 明显偏大说明是黄点抖动（40000 这类小图上
            # 1 面板px=16 世界px，抖动 3~4px 就是 50~60 世界px），此时继续走。
            if prev_dx is not None and prev_dx * dx < 0:
                if abs(dx) <= max(20.0, self._quantum() * 1.5):
                    self.stop()
                    return True
                self._mark_evidence("walk_read_jump")
                prev_dx = None
            prev_dx = dx
            want = KEY_RIGHT if dx > 0 else KEY_LEFT
            if _coast_until is None and press_dir != want:
                if (press_dir
                        and not getattr(self.driver, "handles_direction_switch", False)):
                    self.driver.key_up(press_dir)
                # driver 声明 handles_direction_switch=True 时（_FullmapKbDriver），
                # 换向直接交给 driver 内部 _turn 的「惯性跟随→收脚→枢轴→反按」过渡；
                # 旧写法先 key_up 会把 _held 清成 None，退化成重新起步的 80~240ms 停顿。
                # 占空比续按（同一方向刚被 duty 松开）传 react=False，跳过起步反应延迟（#11）。
                self._key_down(want, react=(want != _duty_last_dir))
                _duty_last_dir = None
                press_dir = want
            # P0-3：主动按住方向键推墙/台阶棱时，1.3s 位移 <12px 即先触发首次跳跃脱困；
            # 脱困后仍无位移则 1.5s 复判失败，避免白白顶墙 3.5s。
            _stuck_thr = (WALK_STUCK_JUMP_S
                          if (not escaped and press_dir is not None)
                          else (1.5 if escaped else 3.5))
            if still_origin is None:
                still_origin = (x, pos[1], self._clock())
            elif abs(x - still_origin[0]) >= 12.0 or abs(pos[1] - still_origin[1]) >= 12.0:
                still_origin = (x, pos[1], self._clock())
            elif self._clock() - still_origin[2] >= _stuck_thr:
                # 卡死脱困：站在垂直侧墙 / 台阶棱上时方向键推不动，只有跳跃能
                # 脱离（实测 40000 P15 右端 x≈399 的竖直 foothold 会把角色顶住，
                # 左右都走不动）。先保持方向短跳一次并延长窗口，仍无进展才失败，
                # 交上层恢复链；否则白白空转 3.5s×N 次。
                if not escaped:
                    escaped = True
                    self._mark_evidence("walk_stuck_jump")
                    self.log(f"⚠️ [走位卡死] x={x:.0f} 目标={target_x:.0f}"
                             f"（3.5s/12px）→ 方向+跳跃脱困")
                    deadline = self._clock() + 1.5
                    try:
                        self.jump_step(want, hold_dir=0.18, post_wait=0.15)
                    except Exception:
                        pass
                    # 跳跃后立刻复核是否真的产生了位移，避免误判成"已脱困"
                    p2 = self._pos()
                    _moved = p2 is not None and (
                        abs(p2[0] - still_origin[0]) >= 12.0
                        or abs(p2[1] - still_origin[1]) >= 12.0)
                    if _moved:
                        still_origin = (p2[0], p2[1], self._clock())
                    else:
                        # 前跳没脱困（小台阶棱/被怪顶住，实测 P1 x≈670 前后都
                        # 走不动）：反向短跳一次再试，落地后下一拍继续走目标。
                        _rev = KEY_RIGHT if want == KEY_LEFT else KEY_LEFT
                        try:
                            self.jump_step(_rev, hold_dir=0.18, post_wait=0.15)
                        except Exception:
                            pass
                        p3 = self._pos()
                        if p3 is not None and (
                                abs(p3[0] - still_origin[0]) >= 12.0
                                or abs(p3[1] - still_origin[1]) >= 12.0):
                            still_origin = (p3[0], p3[1], self._clock())
                    press_dir = None
                    prev_dx = None
                    continue
                self.stop()
                self.last_stuck_reason = "位移停滞3.5s/12px"
                self.log(f"⚠️ [走位卡死] x={x:.0f} 目标={target_x:.0f}（3.5s/12px）")
                return False
            if self._clock() >= deadline:
                # BUG-13：超时判定先于 3.5s 停滞判定，贴墙/绳上时永远进不去脱困分支，
                # 于是每次只空等超时就放弃（实测 16:13 连续 20+ 次超时、角色一像素没动）。
                if not escaped:
                    escaped = True
                    self._mark_evidence("walk_timeout_jump")
                    self.log(f"⚠️ [走位超时] x={x:.0f} 目标={target_x:.0f}"
                             f" → 方向+跳跃脱困（on_rope={int(bool(self._external_climbing()))}）")
                    deadline = self._clock() + 1.2
                    try:
                        self.jump_step(want, hold_dir=0.18, post_wait=0.15)
                    except Exception:
                        pass
                    press_dir = None
                    prev_dx = None
                    continue
                break
            if (speed_scale <= 0.5 and early_takeoff_x is None and _q <= 4.0
                    and abs(dx) <= DUTY_FINE_PX):
                # 量化地图（16px 档）上不做 30/45ms 占空比：反馈精度不足以做过冲抑制，
                # 占空比只会把推进压成"一顿一顿"的小碎步（实测 10px/s，连续按键 130px/s）。
                # #11：占空比只用在最后 DUTY_FINE_PX 内的精修段，长距离先连续按住走位。
                if not self._walk_sleep(DUTY_PRESS_S, humanize=True):
                    return False
                self.driver.key_up(want)
                press_dir = None
                _duty_last_dir = want
                if not self._walk_sleep(DUTY_RELEASE_S, humanize=True):
                    return False
            else:
                if not self._walk_sleep(period):
                    return False
        self.stop()
        # 超时/卡死时带上实位与平台：区分「目标选错（离得很远）」与
        # 「在原地来回晃（战斗击退/边缘反复）」，否则只有目标值无法定位。
        _now_pos = self._pos()
        _where = ""
        if _now_pos is not None:
            _pid = ""
            if self.get_platform_id is not None:
                try:
                    _pid = " 平台=%s" % (self.get_platform_id() or "?")
                except Exception:
                    _pid = ""
            _where = "（实位 x=%.0f y=%.0f%s on_rope=%d）" % (
                _now_pos[0], _now_pos[1], _pid,
                int(bool(self._external_climbing())))
        if (still_origin is not None
                and self._clock() - still_origin[2] >= 3.5):
            self.last_stuck_reason = "位移停滞3.5s/12px"
            self.log(f"⚠️ [走位卡死] 目标={target_x:.0f}{_where}{self._walk_stat(start_x)}"
                     f"（3.5s/12px）")
        else:
            self.log(f"⚠️ [走位超时] 目标={target_x:.0f}{_where}{self._walk_stat(start_x)}")
        return False

    def _walk_stat(self, start_x) -> str:
        """BUG-14：超时时补「走了多远/花了多久/多快」，区分目标太远与按键无效。"""
        if start_x is None:
            return ""
        try:
            elapsed = max(1e-3, self._clock() - self._stat_t0)
            pos = self._pos()
            if pos is None:
                return ""
            moved = abs(float(pos[0]) - float(start_x))
            return "，位移=%.0fpx 耗时=%.1fs 速度=%.0fpx/s" % (
                moved, elapsed, moved / elapsed)
        except Exception:
            return ""

    # ---------------- 跑跳 ----------------

    def jump_step(self, direction, hold_dir: float = JUMP_MAX_AIR_S,
                  jump_hold: float = JUMP_HOLD_S, post_wait: float = 0.0) -> bool:
        d = KEY_LEFT if direction in ("left", KEY_LEFT, -1) else KEY_RIGHT
        self.driver.key_down(d)
        try:
            self._sleep_hold(0.02)                  # 先进入奔跑
            self.driver.key_down(self.jump_key)
            self._sleep_hold(jump_hold)
            self.driver.key_up(self.jump_key)
            # 空中方向键保持 min(0.5,air_time)，否则水平位移不足。
            self._sleep_hold(hold_dir)
        finally:
            self.driver.key_up(self.jump_key)
            self.driver.key_up(d)
        # 落地等待默认交给调用方的 _wait_for_landing（落地即返回，不再固定空等 0.15s）；
        # 走位卡死脱困等不查落地的调用方传 post_wait=0.15 保持旧行为。
        if post_wait > 0.0:
            self._sleep(post_wait)
        return True

    def stationary_jump(self, direction, hold_dir: float = 0.20,
                        post_wait: float = 0.0) -> bool:
        """文档 05 §4.2：先垂直起跳，再于空中补方向，供跑跳失败兜底。"""
        d = KEY_LEFT if direction in ("left", KEY_LEFT, -1) else KEY_RIGHT
        try:
            self.driver.key_down(self.jump_key)
            self._sleep_hold(JUMP_HOLD_S)
            self.driver.key_up(self.jump_key)
            self._sleep_hold(0.05)
            self.driver.key_down(d)
            self._sleep_hold(max(0.0, hold_dir))
        finally:
            self.driver.key_up(self.jump_key)
            self.driver.key_up(d)
        if post_wait > 0.0:
            self._sleep(post_wait)
        return True

    def _wait_for_landing(self, edge, timeout_sec: float = 1.0,
                          to_bounds: Optional[Tuple[float, float]] = None,
                          min_air_s: float = 0.12) -> bool:
        """有位置反馈时核对落点；反馈缺失交由 P3 VERIFY，不盲目补跳。

        P2-H6: 起跳初期前 min_air_s（默认 120ms）内若位置仍贴着起跳点且未见上升，
        禁止提前判 landing_seen（防高差 ≤35px 相邻平台 0ms 假落地提前松方向键）。
        """
        t0 = self._clock()
        start_pos = self._pos()
        saw_pos = False
        saw_air_motion = False
        while self._clock() - t0 < timeout_sec:
            if self._cancel_requested:
                return False
            if self._unexpected_platform():
                return False
            pos = self._pos()
            if pos is not None:
                saw_pos = True
                if start_pos is not None:
                    if (float(pos[1]) <= float(start_pos[1]) - 6.0
                            or abs(float(pos[0]) - float(start_pos[0])) >= 12.0):
                        saw_air_motion = True
                elapsed = self._clock() - t0
                if elapsed < float(min_air_s) and not saw_air_motion:
                    self._sleep(0.03)
                    continue
                y_ok = (edge.target_y is None
                        or min(abs(pos[1] - float(edge.target_y)),
                               abs((pos[1] + 45.0) - float(edge.target_y))) <= 35.0)
                if edge.landing_x_range:
                    lo, hi = edge.landing_x_range
                    x_ok = float(lo) - 30.0 <= pos[0] <= float(hi) + 30.0
                elif edge.landing_x is not None:
                    x_ok = abs(pos[0] - float(edge.landing_x)) <= 50.0
                else:
                    x_ok = True
                # 2026-12-17 #37：x 必须真正进入目标平台范围才算落地——之前 P15→P13
                # 在空中 x=942（<951）就判 landing_seen，VERIFY 窗口内 pid 仍归源台 →
                # 误判失败 → 安全位把角色从目标台拉回源台。
                if x_ok and to_bounds is not None:
                    x_ok = float(to_bounds[0]) <= float(pos[0]) <= float(to_bounds[1])
                if x_ok and y_ok:
                    self._mark_evidence("landing_seen")
                    return True
            self._sleep(0.03)
        return not saw_pos

    def _run_jump_with_fallback(self, edge, direction: str, air: float,
                                source_y: Optional[float],
                                to_bounds: Optional[Tuple[float, float]] = None) -> bool:
        before = self._pos()
        # 走位接力残留的方向键若与本跳方向相反，先松键再起跳，避免双方向同按
        if self.last_walk_dir and self.last_walk_dir != direction:
            self.stop()
        self.last_walk_dir = None
        self.jump_step(direction, hold_dir=min(JUMP_MAX_AIR_S, air))
        if self._wait_for_landing(edge, timeout_sec=max(0.45, air + 0.25),
                                  to_bounds=to_bounds):
            return True
        if self._cancel_requested:
            return False
        current = self._pos()
        near_source = bool(
            self.run_jump_fallback_enabled and before and current
            and (source_y is None or min(abs(current[1] - source_y),
                                         abs((current[1] + 45.0) - source_y)) <= 35.0)
            and (edge.takeoff_x is None or abs(current[0] - edge.takeoff_x) <= 60.0))
        if not near_source:
            return False
        self.log("· [跳跃] 跑跳未到目标且仍在源台，改原地垂直跳兜底")
        self.stop()
        self.stationary_jump(direction)
        return self._wait_for_landing(edge, timeout_sec=max(0.45, air + 0.25),
                                      to_bounds=to_bounds)

    # ---------------- 自然下落 ----------------
    def walk_off_drop(self, direction: str, exit_x: float, landing_x: float,
                      target_y: float, timeout_sec: float = 3.5) -> bool:
        """04 §4.4：走过台沿，按水平位置/自然下落时间在目标安全区附近松方向。"""
        d = KEY_LEFT if direction in ("left", KEY_LEFT, -1) else KEY_RIGHT
        sign = -1 if d == KEY_LEFT else 1
        start = self._pos()
        if not self.walk_to_x(exit_x, tolerance=6.0, timeout_sec=timeout_sec,
                              early_takeoff_x=exit_x):
            return False
        if self.last_walk_dir and self.last_walk_dir != d:
            self.stop()                 # 接力方向与下走方向相反时必须先松键
        self.last_walk_dir = None
        self.driver.key_down(d)
        t0 = self._clock()
        fall = (natural_fall_time(float(target_y) - (start[1] + 45.0))
                if start else 0.0)
        release_after = abs(float(landing_x) - float(exit_x)) / JUMP_VX
        # 当 landing_x == exit_x（紧贴台沿直接走落）时 release_after=0，但 walk_to_x
        # 允许 tolerance=6px 提前收尾（人可能还站在台沿内侧），不能第 0 拍就松键；
        # 至少按到跨过 landing_x（或确认已下落），并用 step_off_max_s 防止走飞。
        step_off_max_s = max(release_after, 0.25)
        landed = False
        try:
            while self._clock() - t0 < max(0.2, fall + 1.0):
                if self._cancel_requested:
                    return False
                if self._unexpected_platform():
                    return False
                pos = self._pos()
                elapsed = self._clock() - t0
                if pos is not None:
                    crossed_landing = ((sign > 0 and pos[0] >= landing_x)
                                       or (sign < 0 and pos[0] <= landing_x))
                    dropped = start is None or pos[1] - start[1] >= 3.0
                    if (crossed_landing
                            or (dropped and elapsed >= release_after)
                            or elapsed >= step_off_max_s):
                        self.driver.key_up(d)
                    if (dropped and min(abs(pos[1] - target_y),
                                        abs((pos[1] + 45.0) - target_y)) <= 35.0
                            and abs(pos[0] - landing_x) <= 45.0):
                        landed = True
                        break
                elif elapsed >= step_off_max_s:
                    self.driver.key_up(d)
                self._sleep(0.02)
        finally:
            self.driver.key_up(d)
        if landed:
            self._mark_evidence("drop_seen")
        return landed or self._pos() is None

    # ---------------- 下跳 ----------------
    def down_jump(self, timeout_sec: float = 1.2, drop_px: float = 40.0,
                  timings: Optional[dict] = None, wait_land_sec: Optional[float] = None,
                  retry_enabled: bool = True) -> bool:
        """文档 05 §4.3 六阶段下跳；所有毫秒时长均可由 timings 覆盖。"""
        cfg = dict(DOWN_JUMP_TIMINGS)
        for key in cfg:
            if timings and key in timings:
                try:
                    cfg[key] = max(0.0, float(timings[key]))
                except (TypeError, ValueError):
                    pass
        start = self._pos()
        confirmed = False
        landed = False

        def raw_drop() -> Optional[float]:
            pos = self._pos()
            if start is None or pos is None:
                return None
            return pos[1] - start[1]

        try:
            # 1. 起跳前中性缓冲（#16：默认配置下 35% 概率省略，避免六阶段固定节拍；
            #    调用方显式传 timings 时保持完整阶段，便于标定与单测）
            if timings is not None or random.random() >= 0.35:
                self._sleep_hold(cfg["pre_neutral_ms"] / 1000.0)
            # 2. DOWN 预压。
            self.driver.key_down(KEY_DOWN)
            self._sleep_hold(cfg["down_prep_ms"] / 1000.0)
            # 3. 保持 DOWN，首按 Jump。
            self.driver.key_down(self.jump_key)
            self._sleep_hold(cfg["jump_hold_ms"] / 1000.0)
            self.driver.key_up(self.jump_key)
            drop = raw_drop()
            confirmed = drop is not None and drop >= 3.0
            # 等待小地图观测滞后窗（≤0.14s）再决定是否补跳，避免每次正常下跳都被
            # 滞后读数误判成未下落而机械双击跳跃键。
            if not confirmed and retry_enabled:
                _lag_wait = min(0.14, cfg["post_down_hold_ms"] / 1000.0)
                _t_lag = self._clock()
                while self._clock() - _t_lag < _lag_wait:
                    if self._cancel_requested:
                        return False
                    if self._unexpected_platform():
                        return False
                    drop = raw_drop()
                    if drop is not None and drop >= 3.0:
                        confirmed = True
                        break
                    self._sleep(0.02)
            # 4. 滞后窗后仍无 raw Y 下落证据时，保持 DOWN 补按一次。
            if self._cancel_requested:
                return False
            if retry_enabled and not confirmed:
                self.driver.key_down(self.jump_key)
                self._sleep_hold(cfg["retry_jump_hold_ms"] / 1000.0)
                self.driver.key_up(self.jump_key)
            # 5. 在下落确认或最长 DOWN 保持时间到达后立即松 DOWN。
            t0 = self._clock()
            hold_limit = min(float(timeout_sec), cfg["post_down_hold_ms"] / 1000.0)
            while self._clock() - t0 < hold_limit and not confirmed:
                if self._cancel_requested:
                    return False
                if self._unexpected_platform():
                    return False
                drop = raw_drop()
                confirmed = drop is not None and drop >= 3.0
                if confirmed:
                    break
                self._sleep(0.02)
        finally:
            self._safe_key_up(self.jump_key, KEY_DOWN)
        self._sleep_hold(cfg["post_neutral_ms"] / 1000.0)
        # 6. 等待着陆；调用方 wait_land_sec 优先于 timings。
        wait_land = (float(wait_land_sec) if wait_land_sec is not None
                     else cfg["wait_land_ms"] / 1000.0)
        t0 = self._clock()
        while self._clock() - t0 < max(0.0, wait_land):
            if self._cancel_requested:
                return False
            if self._unexpected_platform():
                return False
            drop = raw_drop()
            if drop is not None and drop >= 3.0:
                confirmed = True
            if drop is not None and drop >= drop_px:
                landed = True
                break
            self._sleep(0.03)
        drop = raw_drop()
        landed = landed or (drop is not None and drop >= drop_px)
        if confirmed or landed:
            self._mark_evidence("drop_seen")
        return confirmed or landed

    # ---------------- 爬梯 ----------------
    def _tap_dir(self, key: str, seconds: float, react: bool = True) -> None:
        """按住方向键固定时长后松开（用时间控制位移，不依赖滞后的位置反馈）。

        react=False 时（driver 支持）跳过「从静止起步」的反应延迟（#12 连续脉冲续按）。
        """
        self._key_down(key, react=react)
        try:
            self._sleep_hold(max(0.02, float(seconds)))
        finally:
            self._safe_key_up(key)

    def _wait_x_update(self, base_x: float, timeout_sec: float = 0.15) -> None:
        """短脉冲后等位置读数更新：20ms 轮询，读数变化、取消或超时即返回（替代固定 0.15s）。(#12)"""
        t0 = self._clock()
        while self._clock() - t0 < timeout_sec:
            if self._cancel_requested:
                return
            self._sleep(0.02)
            if self._cancel_requested:
                return
            p = self._pos()
            if p is not None and abs(float(p[0]) - float(base_x)) >= 1.0:
                return

    def _align_x(self, target_x: float, tol: float = CLIMB_ALIGN_TOL,
                 max_rounds: int = 10, speed: float = CLIMB_SPEED_EST,
                 bounds: Optional[Tuple[float, float]] = None):
        """短脉冲逼近 target_x（不用 walk_to_x：它靠 dx 变号刹车，
        位置反馈滞后时会直接冲过目标 50~80px）。返回 (是否够近, 最后读数)。

        bounds=(x_min, x_max) 给定时，读数已经贴到边界就不再往外按，
        避免滞后读数让角色继续迈步踩空。
        #12：离目标远（>CLIMB_WALK_PX）先用 walk_to_x 连续走到 CLIMB_FINE_PX 内，
        再短脉冲精修；脉冲后等位置更新替代固定 0.15s；连续脉冲第 2 轮起不吃起步延迟。
        """
        lo = float(bounds[0]) if bounds else None
        hi = float(bounds[1]) if bounds else None
        pos = self._pos()
        if pos is not None:
            _far = abs(float(target_x) - float(pos[0]))
            if _far > CLIMB_WALK_PX:
                _sgn = 1.0 if float(target_x) > float(pos[0]) else -1.0
                _stop_x = float(target_x) - _sgn * CLIMB_FINE_PX
                try:
                    self.walk_to_x(
                        _stop_x, tolerance=CLIMB_FINE_PX * 0.5,
                        timeout_sec=max(1.2, _far / max(1.0, speed) * 1.6 + 0.6),
                        platform_bounds=bounds, safe_margin=0.0)
                except Exception:
                    pass
                pos = self._pos()
        # 每轮最多走 speed*0.3 左右，梯子在平台另一侧时动辄 300px+，
        # 固定 10 轮会停在半路跑去盲扫，所以按剩余距离给轮数（留 6 轮收尾）。
        if pos is not None:
            need = int(abs(float(target_x) - pos[0]) / max(1.0, speed * 0.25)) + 6
            max_rounds = max(max_rounds, min(need, 60))
        prev_x = None
        still = 0
        _pulse_idx = 0
        for _ in range(max_rounds):
            if self._cancel_requested:
                return False, self._pos()
            pos = self._pos()
            if pos is None:
                self._sleep(0.08)
                continue
            dx = float(target_x) - pos[0]
            if abs(dx) <= tol:
                return True, pos
            if lo is not None and ((dx > 0 and pos[0] >= hi) or
                                   (dx < 0 and pos[0] <= lo)):
                break                    # 已贴边，再按就掉下去了
            # 连续两轮读数几乎不动 = 被挡住/掉层了，再点也是空按
            if prev_x is not None and abs(pos[0] - prev_x) < 2.0:
                still += 1
                if still >= 2:
                    break
            else:
                still = 0
            prev_x = pos[0]
            # 只按住到目标所需时长的 80%，留出反馈滞后的余量
            dur = min(max(abs(dx) / max(1.0, speed) * 0.8, 0.05), 0.30)
            if self._cancel_requested:
                return False, pos
            self._tap_dir(KEY_RIGHT if dx > 0 else KEY_LEFT, dur,
                          react=(_pulse_idx == 0))
            _pulse_idx += 1
            self._wait_x_update(pos[0], timeout_sec=0.15)
        pos = self._pos()
        return (pos is not None and abs(float(target_x) - pos[0]) <= tol * 2), pos

    def _wait_rope_release(self, timeout_sec: float) -> bool:
        """等脱离绳状态：有 is_climbing 反馈时 30ms 轮询到脱离/超时；无反馈退回固定等待。

        原来 _top_exit/_finish_attached_rope 收尾固定 sleep 0.20/0.25s，
        实际翻越瞬间就被读成脱离也要干等；改成轮询后脱离即返回。
        """
        if self._cancel_requested:
            return False
        if self.get_is_climbing is None:
            self._sleep(timeout_sec)
            return not self._cancel_requested
        t0 = self._clock()
        while self._clock() - t0 < timeout_sec:
            if self._cancel_requested:
                return False
            try:
                if not self.get_is_climbing():
                    return True
            except Exception:
                break
            self._sleep(0.03)
        return False

    def _top_exit(self, target_bounds: Optional[Tuple[float, float]] = None) -> None:
        """梯顶翻越（文档 05 §4.4 adaptive_top_exit）：朝目标平台内侧轻点方向 + 点跳。"""
        if not target_bounds:
            return
        lo, hi = float(target_bounds[0]), float(target_bounds[1])
        pos = self._pos()
        x = pos[0] if pos else 0.5 * (lo + hi)
        mid = 0.5 * (lo + hi)
        if abs(mid - x) < 8.0:
            return                              # 已经在平台中间，无需翻越
        self._tap_dir(KEY_RIGHT if mid > x else KEY_LEFT, CLIMB_TOP_TAP_S)
        if self._cancel_requested:
            return
        self._sleep_hold(0.05)
        if self._cancel_requested:
            return
        self.driver.key_down(self.jump_key)
        try:
            self._sleep_hold(CLIMB_TOP_JUMP_S)
        finally:
            self._safe_key_up(self.jump_key)
        self._wait_rope_release(0.20)

    def _climbed_to_target_surface(self, body_y: float) -> bool:
        """严格到顶判定：脚底真正平齐或略高于目标平台面（<= to_node.y + 6px）才松 Up。"""
        edge = self._active_edge
        graph = getattr(self, "graph", None)
        if edge is None or graph is None:
            return False
        try:
            to_node = (getattr(graph, "nodes", None) or {}).get(int(edge.to_id))
            if to_node is None:
                return False
            feet_y = float(body_y) + 45.0
            return feet_y <= float(to_node.y) + 6.0
        except (TypeError, ValueError, AttributeError):
            return False

    def _below_rope_top(self, body_y: float, margin_px: float = 24.0) -> bool:
        """判断是否仍远低于绳顶/目标台面（> margin_px），用于防 16px 量化中途误判到顶停滞。"""
        edge = self._active_edge
        if edge is None:
            return False
        feet_y = float(body_y) + 45.0
        graph = getattr(self, "graph", None)
        if graph is not None:
            try:
                to_node = (getattr(graph, "nodes", None) or {}).get(int(edge.to_id))
                if to_node is not None:
                    return feet_y > float(to_node.y) + float(margin_px)
            except (TypeError, ValueError, AttributeError):
                pass
        rb = self._rope_bounds(edge)
        if rb is not None:
            return feet_y > float(rb[0]) + float(margin_px)
        return False

    def _climb_until_top(self, vert: str, max_sec: float = CLIMB_CLIMB_MAX_S,
                         target_bounds=None) -> bool:
        """已抓住的梯子上持续按住 vert，直到 y 停滞（到顶/到底）或超时。"""
        t0 = self._clock()
        last_y = None
        still_since = None
        moved = False
        while self._clock() - t0 < max_sec:
            if self._cancel_requested:
                return False
            if self._unexpected_platform(on_rope_climb=True):
                return False
            if not moved and last_y is not None and self._clock() - t0 >= CLIMB_STUCK_S:
                self._mark_evidence("climb_stuck")
                self.last_stuck_reason = "爬梯2.0s无Y进度"
                self.log("⚠️ [爬梯卡死] 2.0s 无任何爬行方向 Y 进度")
                return False
            pos = self._pos()
            if pos is not None:
                y = float(pos[1])
                if vert == KEY_UP and self._climbed_to_target_surface(y):
                    moved = True
                    break
                progress = (((last_y - y) if vert == KEY_UP else (y - last_y))
                            if last_y is not None else 0.0)
                if last_y is not None and progress >= 2.0:
                    moved = True
                    still_since = None
                elif last_y is not None and moved:
                    # 只在确认动过之后才计时停滞：刚抓住的头 0.6s 读数还是滞后的旧值，
                    # 过早计时会把刚到手的梯子松开。
                    still_since = still_since or self._clock()
                    stall_lim = (CLIMB_MID_STALL_S
                                 if (vert == KEY_UP
                                     and self._below_rope_top(y)
                                     and self._external_climbing())
                                 else CLIMB_STALL_S)
                    if self._clock() - still_since >= stall_lim:
                        break
                last_y = y
            self._sleep(CLIMB_POLL_S)
        return moved

    def _climb_to_y(self, vert: str, target_y: float,
                    max_sec: float = CLIMB_CLIMB_MAX_S,
                    feet_offset: float = 45.0) -> bool:
        """双绳侧跳使用：爬到指定绳窗高度即松键，不继续到绳端。

        P2-H3: target_y（edge.takeoff_y）是脚底/平台面口径，pos[1] 是身体中心，
        统一加 feet_offset=45.0 比较，消除向上少爬 45px / 向下多爬 45px 误差。
        """
        up = vert == KEY_UP
        t0 = self._clock()
        last_y = None
        still_since = None
        while self._clock() - t0 < max_sec:
            if self._cancel_requested:
                return False
            if self._unexpected_platform(on_rope_climb=True):
                return False
            pos = self._pos()
            if pos is not None:
                y = float(pos[1]) + float(feet_offset)
                if (up and y <= target_y + 4.0) or (not up and y >= target_y - 4.0):
                    return True
                if last_y is not None and abs(y - last_y) < 1.0:
                    still_since = still_since or self._clock()
                    if self._clock() - still_since >= CLIMB_STUCK_S:
                        self._mark_evidence("climb_stuck")
                        self.last_stuck_reason = "爬梯2.0s无Y进度"
                        return False
                else:
                    still_since = None
                last_y = y
            self._sleep(CLIMB_POLL_S)
        return False

    def climb_ladder(self, ladder_x: float, up: bool = True,
                     timeout_sec: float = CLIMB_CLIMB_MAX_S,
                     moved_px: float = 25.0,
                     bounds: Optional[Tuple[float, float]] = None,
                     target_bounds: Optional[Tuple[float, float]] = None,
                     stop_y: Optional[float] = None) -> bool:
        """对齐 → 盲扫抓梯 → 持续爬到顶。

        位置反馈滞后较大，无法靠闭环精确停在梯子中轴，因此：
          1) 先粗对齐到 ±CLIMB_ALIGN_TOL（CLIMB_DOWN 收紧至 ±8~10px 并停稳消滑行）；
          2) 以当前点为基准试探入梯，CLIMB_DOWN 采用对称递增微调防止趴地卡死；
          3) 一旦抓住就不松手，继续爬到 y 停滞，避免停在梯子中间掉下去。
        """
        lo = hi = None
        raw_lo = raw_hi = None
        if bounds:
            try:
                raw_lo, raw_hi = float(bounds[0]), float(bounds[1])
            except (TypeError, ValueError, IndexError):
                raw_lo = raw_hi = None
            if raw_lo is not None:
                lo = raw_lo + CLIMB_EDGE_MARGIN
                hi = raw_hi - CLIMB_EDGE_MARGIN
                if hi <= lo:
                    lo = hi = raw_lo = raw_hi = None

        tx = float(ladder_x)
        ladder_outside = False
        if raw_lo is not None and not (raw_lo <= tx <= raw_hi):
            gap = (tx - raw_hi) if tx > raw_hi else (raw_lo - tx)
            if gap > CLIMB_EDGE_TOL:
                self.log("⚠️ [爬梯] 梯子 x=%.0f 在平台 [%.0f,%.0f] 外 %.0fpx（>%.0f），"
                         "该边不可达，跳过" % (tx, raw_lo, raw_hi, gap, CLIMB_EDGE_TOL))
                return False
            ladder_outside = True
            m = CLIMB_EDGE_MARGIN_OUT
            lo, hi = raw_lo + m, raw_hi - m
            if hi <= lo:
                lo = hi = None
            clamped = min(max(tx, lo), hi) if lo is not None else tx
            self.log("· [爬梯] 梯子 x=%.0f 略超出平台 [%.0f,%.0f]，夹到 %.0f"
                     % (tx, raw_lo, raw_hi, clamped))
            tx = clamped

        # 量化感知 + P2-H5: CLIMB_DOWN 入梯判定极严（±8~10px），收紧对齐容差
        _q = self._quantum()
        if not up:
            _align_tol = (min(10.0, max(6.0, 0.45 * _q))
                          if _q > 4.0 else 8.0)
            _step = 8.0
        else:
            _align_tol = CLIMB_ALIGN_TOL
            _step = CLIMB_STEP_PX
            if _q > 4.0:
                _align_tol = max(CLIMB_ALIGN_TOL, _q * 0.7)
                if _q > _step:
                    _step = _q
        # 梯子在平台外时只有「贴边」这一个可试位置，对齐要更紧
        ok, pos = self._align_x(tx, tol=6.0 if ladder_outside else _align_tol,
                               bounds=(lo, hi) if lo is not None else None)
        if _q > 4.0:
            self.log("· [爬梯] 量化=%.1fpx → 对齐容差 %.0fpx、扫描步长 %.1fpx"
                     "（%s）" % (_q, _align_tol, _step,
                                "下梯收紧对齐" if not up else "区间内不回调"))
        # P2-H5: 修复死代码（原 > CLIMB_ALIGN_TOL 与 ok=True 互斥永远不执行）
        if (ok and not ladder_outside and _q <= 6.0 and pos
                and abs(tx - pos[0]) > 8.0):
            self.walk_to_x(tx, tolerance=max(ALIGN_TOL, 6.0), timeout_sec=1.2,
                           platform_bounds=(lo, hi) if lo is not None else None,
                           safe_margin=0.0, speed_scale=1.0)
            pos = self._pos()
        # P2-H5: 向下爬梯前必须先松左右键停稳 80~120ms 消除滑行惯性，避免按 Down 变趴地
        if not up:
            self.stop()
            self._sleep_hold(random.uniform(0.08, 0.12))
            if self._cancel_requested:
                return False
            pos = self._pos() or pos
        cur_x = pos[0] if pos else float("nan")
        self.log("· [爬梯] 粗对齐 x=%.0f（目标 %.0f，%s）" % (
            cur_x, tx, "够近" if ok else "超出容差，靠扫描兜底"))
        if not ok and abs(cur_x - tx) > max(3 * _align_tol, 90.0):
            self.log("⚠️ [爬梯] 对齐失败 x=%.0f 距目标 %.0f 差 %.0fpx，跳过扫描"
                     % (cur_x, tx, abs(cur_x - tx)))
            return False

        vert = KEY_UP if up else KEY_DOWN
        base = tx if ladder_outside else (cur_x if cur_x == cur_x else tx)
        if ladder_outside:
            if hi is not None and tx >= hi:
                inward = KEY_LEFT
            elif lo is not None and tx <= lo:
                inward = KEY_RIGHT
            elif raw_lo is not None and raw_hi is not None:
                inward = KEY_LEFT if tx >= 0.5 * (raw_lo + raw_hi) else KEY_RIGHT
            else:
                inward = KEY_LEFT
            _in_sgn = -1.0 if inward == KEY_LEFT else 1.0
            targets = [base]
            for _k in (1, 2):
                targets.append(base + _in_sgn * _k * _step * random.uniform(0.7, 1.3))
            if lo is not None:
                targets = [min(max(v, lo), hi) for v in targets]
        elif not up:
            # P2-H5: 向下入梯趴地试探——优先朝绳心一侧递增试探，避免偏停单侧扫不到绳心
            _sign_d = 1.0 if tx >= base else -1.0
            targets = [base] + [
                base + off for off in (
                    _sign_d * 8.0, -_sign_d * 8.0,
                    _sign_d * 16.0, -_sign_d * 16.0,
                    _sign_d * 24.0, -_sign_d * 24.0,
                )
            ]
            if lo is not None:
                targets = [min(max(v, lo), hi) for v in targets]
            _uniq = []
            for _t in targets:
                if all(abs(_t - _u) >= 3.0 for _u in _uniq):
                    _uniq.append(_t)
            targets = _uniq
        else:
            sign = 1 if tx >= base else -1
            offsets = [
                sign * _step * random.uniform(0.7, 1.3),
                sign * 2.0 * _step * random.uniform(0.7, 1.3),
                -sign * _step * random.uniform(0.7, 1.3),
            ]
            random.shuffle(offsets)
            targets = [base] + [base + off for off in offsets]
            if lo is not None:
                targets = [min(max(v, lo), hi) for v in targets]
            _uniq = []
            for _t in targets:
                if all(abs(_t - _u) >= 4.0 for _u in _uniq):
                    _uniq.append(_t)
            targets = _uniq

        # P2-H5: mag=4 量化下 1 格=16px，下梯入梯位移判据放宽到 max(12, 0.85*q)
        _need_dy = (min(float(moved_px), max(12.0, 0.85 * _q))
                    if (not up and _q > 4.0) else float(moved_px))

        prev_x = base
        for i, want_x in enumerate(targets):
            if self._cancel_requested:
                return False
            delta_px = want_x - prev_x
            prev_x = want_x
            if abs(delta_px) >= (3.0 if not up else 4.0):
                # P2-H5: 按真实跨度放行微调时长（上限 0.40s），避免大跨度反扫被 45ms 硬截断困在单侧
                tap_s = (min(0.40, max(0.025, abs(delta_px) / CLIMB_SPEED_EST))
                         if not up else min(0.30, abs(delta_px) / CLIMB_SPEED_EST))
                self._tap_dir(KEY_RIGHT if delta_px > 0 else KEY_LEFT,
                              tap_s, react=False)
                self._sleep_hold(random.uniform(0.06, 0.12) if not up
                                 else random.uniform(0.08, 0.20))
            # 每次按 vert 前重新采样当前位置基准，避免跨轮累积 y_ext 造成斜坡/抖动假入梯
            ref_p = self._pos()
            y_ref = float(ref_p[1]) if ref_p else None
            y_ext = y_ref
            self.driver.key_down(vert)
            try:
                t0 = self._clock()
                self._sleep_hold(CLIMB_GRAB_PRESS_S)
                grabbed = self._external_climbing()
                x_at_press = None
                last_probe_y = y_ref
                mono_down = 0
                while self._clock() - t0 < CLIMB_GRAB_HOLD and not grabbed:
                    if self._cancel_requested:
                        return False
                    p = self._pos()
                    if self._external_climbing():
                        grabbed = True
                        break
                    if p and y_ref is not None:
                        if x_at_press is None:
                            x_at_press = p[0]
                        if y_ext is None:
                            y_ext = p[1]
                        y_ext = min(y_ext, p[1]) if up else max(y_ext, p[1])
                        if not up and last_probe_y is not None:
                            if float(p[1]) >= float(last_probe_y) + 2.0:
                                mono_down += 1
                                last_probe_y = float(p[1])
                        dy = y_ext - y_ref
                        if (up and dy <= -_need_dy) or (
                                not up and (dy >= _need_dy or (mono_down >= 2 and dy >= 6.0))):
                            # 文档 05 §4.4 is_climbing：黄点 X 锁死 + Y 方向进度。
                            if abs(p[0] - x_at_press) <= CLIMB_GRAB_X_TOL:
                                grabbed = True
                                break
                    self._sleep(0.05)
                if grabbed:
                    self._mark_evidence("rope_seen")
                    self.log("· [爬梯] 抓住梯子（第 %d 次尝试，Δy=%.0f）"
                             % (i + 1, y_ext - y_ref if y_ref is not None else 0))
                    if stop_y is not None:
                        reached = self._climb_to_y(vert, stop_y, timeout_sec)
                        self.driver.key_up(vert)
                        return reached
                    climbed = self._climb_until_top(
                        vert, timeout_sec, target_bounds=target_bounds)
                    if not climbed:
                        self.driver.key_up(vert)
                        return False
                    # 已完成 _climb_until_top，传 already_climbed=True 避免二次爬顶卡死 2.0s
                    return self._finish_attached_rope(
                        target_bounds, up=(vert == KEY_UP),
                        timeout_sec=timeout_sec, already_climbed=True)
            finally:
                self.driver.key_up(vert)
            self._sleep_hold(0.08)

        self.log("⚠️ [爬梯] %d 次尝试仍未抓住（x≈%.0f 目标 %.0f）"
                 % (len(targets), (self._pos() or (float("nan"), 0))[0], tx))
        return False

    # ---------------- 跳抓 / 双绳侧跳 ----------------
    def _wait_rope_attach(self, ladder_x: float, reference,
                          up: bool = True, timeout_sec: float = CLIMB_GRAB_HOLD) -> bool:
        """按住上键等待「真的抓住绳」。

        2026-12-16 重做判据：宿主 locator["on_rope"] 只是几何（|x−绳轴|≤10 且脚底在绳段内），
        飞过绳轴时也 True；旧版还有「|x−绳|≤12 且 y 升 8px」，跳跃上升本身就能满足 →
        假成功（22:36:58 / 22:37:18 判成功，实际落在绳右侧地面）。现在只认真实攀爬证据：
        x 连续 ROPE_ATTACH_LOCK_S 贴在绳轴 ±ROPE_ATTACH_X_TOL（raw 量化 +4px）内，
        且期间按住上键 y 上升 ≥ ROPE_ATTACH_Y_PX。

        2026-12-17 S4（29c）：在窗判定只用量化 raw x——之前取 min(|fine_x−绳|,|raw−绳|)，
        fine_x 滞后让「贴绳起跳横飞擦窗」也凑满 0.25s → 假 rope_seen（01:29:32 实测，
        raw 已 674→690→693 出窗仍判吸附）。
        """
        t0 = self._clock()
        repress_done = False
        last_pos = None
        lock_since = None
        lock_y = None
        lock_xmin = lock_xmax = None
        vis_mid_hits = 0
        last_vis_key = None
        use_mono_guard = (self._clock is time.monotonic)
        ref_y = (float(reference[1])
                 if (reference is not None and len(reference) >= 2) else None)
        land_last_y = None
        land_still_since = None
        while self._clock() - t0 < timeout_sec:
            if self._cancel_requested:
                return False
            if self._unexpected_platform():
                return False
            pos = self._pos()
            self._sample_air("attach")
            now = self._clock()
            if pos is not None:
                last_pos = pos
                # S4（29c 假阳性）：在窗判定只用量化 raw x，不再用滞后的 _fine_x 凑满 0.25s
                # 锁定——实测起跳被推出窗外时 fine_x 仍显示窗内（674 静止 0.16s → 690→693
                # 却判了 rope_seen）。
                # 2026-12-17 40002：rope_x 取自地图 JSON 的梯子 x，角色真挂上绳时 raw x 比它
                # 偏 −15~−20px（40001 656 vs 671；40002 569 vs 587，实测已爬上 y 357→166
                # 仍判未吸附 → 8/8 失败死循环）。容差放宽到 ±(12+12)=24，同时加「锁定期间
                # raw x 波动 ≤12px」门槛：横飞擦窗 674→690→693（波动 19）会打断重计，
                # 29c 假阳性不复发（离线模拟：40001 假阳性 NO、真吸附 0.54s ✓、40002 真吸附 0.85s ✓）。
                x = float(pos[0])
                # 视觉快速吸附通道：要求 2 个不同视觉帧（按 seq/ts 去重，且不得早于起跳时刻）
                # 均确认 realme=middle 并在宽松绳轴内，杜绝单帧滞留被 30ms 轮询连读误判。
                if self.get_visual_climbing is not None:
                    try:
                        _raw_vc = self.get_visual_climbing()
                    except Exception:
                        _raw_vc = None
                    if isinstance(_raw_vc, tuple) and len(_raw_vc) >= 2:
                        _vc = _raw_vc[0]
                        _vts = _raw_vc[1]
                        _vseq = _raw_vc[2] if len(_raw_vc) >= 3 else None
                    else:
                        _vc = _raw_vc
                        _vts = None
                        _vseq = None
                    if _vc is True and abs(x - ladder_x) <= ROPE_ATTACH_X_TOL + 24.0:
                        _stale_pre_jump = (
                            use_mono_guard and _vts is not None
                            and float(_vts) < t0 - 0.05)
                        if not _stale_pre_jump:
                            _vkey = (
                                ("seq", int(_vseq)) if _vseq is not None
                                else (("ts", round(float(_vts), 6))
                                      if _vts is not None else None))
                            if _vkey is None or _vkey != last_vis_key:
                                last_vis_key = _vkey
                                vis_mid_hits += 1
                                if vis_mid_hits >= 2:
                                    self._mark_evidence("rope_seen")
                                    return True
                    else:
                        vis_mid_hits = 0
                        if _vseq is not None:
                            last_vis_key = ("seq", int(_vseq))
                        elif _vts is not None:
                            last_vis_key = ("ts", round(float(_vts), 6))
                if abs(x - ladder_x) <= ROPE_ATTACH_X_TOL + 12.0:
                    y = float(pos[1])
                    if lock_since is None:
                        lock_since, lock_y = now, y
                        lock_xmin = lock_xmax = x
                    else:
                        lock_xmin = min(lock_xmin, x)
                        lock_xmax = max(lock_xmax, x)
                        if lock_xmax - lock_xmin > 12.0:
                            lock_since, lock_y = now, y
                            lock_xmin = lock_xmax = x
                        else:
                            progress = (lock_y - y) if up else (y - lock_y)
                            if (now - lock_since >= ROPE_ATTACH_LOCK_S
                                    and progress >= ROPE_ATTACH_Y_PX):
                                self._mark_evidence("rope_seen")
                                return True
                else:
                    lock_since = None
                    lock_y = None
                    lock_xmin = lock_xmax = None
                # P0-1：起跳 ≥0.35s 后若未进入锁绳且 Y 已回落到起跳基准附近并停稳 0.10s，
                # 说明本次已落地未吸附，提前退出避免按住 Up 干等超时。
                if up and lock_since is None and ref_y is not None and (now - t0) >= 0.35:
                    _cur_y = float(pos[1])
                    if _cur_y >= ref_y - 12.0:
                        if land_last_y is None or abs(_cur_y - land_last_y) >= 2.0:
                            land_last_y = _cur_y
                            land_still_since = now
                        elif now - land_still_since >= 0.10:
                            self.log("· [抓绳] 落地提前退出：t=%.2fs x=%.1f y=%.1f"
                                     % (now - t0, x, _cur_y))
                            return False
                    else:
                        land_last_y = None
                        land_still_since = None
                else:
                    land_last_y = None
                    land_still_since = None
            # #14：去掉每 0.12s 定时重发 key_down(up) 的 8Hz 节拍——Up 一直按住即可；
            # 只保留一次补发（串口单帧丢键兜底：实测 40000 P17→P11 曾连续未抓中）。
            if up and not repress_done and self._clock() - t0 >= 0.25:
                repress_done = True
                try:
                    self.driver.key_down(KEY_UP)
                except Exception:
                    pass
            self._sleep(0.03)
        # 失败取证：抓绳时刻的实际位置与绳轴偏差，供复盘（本帧只打一条）
        if last_pos is not None:
            self.log("· [抓绳] 未吸附：位置 x=%.1f（绳轴 %.1f，偏差 %.1fpx）y=%.1f"
                     % (last_pos[0], ladder_x, last_pos[0] - ladder_x, last_pos[1]))
        else:
            self.log("· [抓绳] 未吸附：位置读数丢失（world_pos=None）")
        return False

    def _wait_rope_fall_landing(self, timeout_sec: float = 0.6) -> bool:
        """跳抓未吸附后等落地：位置连续 ≥0.10s 不变（或读数丢失 0.20s）才继续。(#14)

        原固定 _sleep(0.20) 在长滞空时会在空中就发下一跳（原地连蹦），节奏也固定。
        """
        t0 = self._clock()
        last = None
        last_change = t0
        while self._clock() - t0 < timeout_sec:
            if self._cancel_requested:
                return False
            pos = self._pos()
            now = self._clock()
            if pos is None:
                if now - t0 >= 0.20:
                    return True
                self._sleep(0.03)
                continue
            if (last is None or abs(float(pos[1]) - float(last[1])) >= 1.0
                    or abs(float(pos[0]) - float(last[0])) >= 1.0):
                last = pos
                last_change = now
            elif now - last_change >= 0.10:
                return True
            self._sleep(0.03)
        return False

    def _reached_rope_target(self, target_bounds, up: bool = True) -> bool:
        """判断是否已爬上/下达目标平台面，避免站在绳口上方时被纯几何 on_rope 误触发补跳。"""
        edge = self._active_edge
        if edge is None:
            return False
        try:
            to_id = int(edge.to_id)
        except (TypeError, ValueError, AttributeError):
            return False
        to_node = None
        graph = getattr(self, "graph", None)
        if graph is not None:
            try:
                to_node = (getattr(graph, "nodes", None) or {}).get(to_id)
            except Exception:
                to_node = None
        pos = self._pos()
        # 1) 平台归属已切换到目标平台（且高度贴合目标台面）→ 已自然站上平台
        if self.get_platform_id is not None:
            try:
                pid = self.get_platform_id()
            except Exception:
                pid = None
            if pid is not None and int(pid) == to_id:
                if to_node is None or pos is None:
                    return True
                try:
                    expected_y = float(to_node.y) - 45.0
                    if abs(float(pos[1]) - expected_y) <= V5_FIT_Y_TOL:
                        return True
                except (TypeError, ValueError, AttributeError):
                    return True
        # 2) 归属刷新滞后时兜底：脚底已贴合目标平台面且 X 在目标平台内
        if to_node is not None and pos is not None:
            try:
                x = float(pos[0])
                feet_y = float(pos[1]) + 45.0
                if (float(to_node.x_min) - 8.0 <= x <= float(to_node.x_max) + 8.0
                        and abs(feet_y - float(to_node.y)) <= 24.0):
                    return True
            except (TypeError, ValueError, AttributeError):
                pass
        return False

    def _finish_attached_rope(self, target_bounds, up: bool = True,
                              timeout_sec: Optional[float] = None,
                              already_climbed: bool = False) -> bool:
        vert = KEY_UP if up else KEY_DOWN
        if not already_climbed:
            climbed = (self._climb_until_top(vert, timeout_sec, target_bounds=target_bounds)
                       if timeout_sec is not None
                       else self._climb_until_top(vert, target_bounds=target_bounds))
            if not climbed:
                # S4（29c）：没爬上去（卡死或没动）都算未吸附失败，不能把空气跳当成功。
                self.driver.key_up(vert)
                return False
        self.driver.key_up(vert)
        # 爬绳到顶自然站上平台即可，不再无条件触发固定补跳：
        # 宿主 on_rope 是纯几何判据（|x-绳|<=32 且脚底在绳段±4px 内），
        # 人已站上绳口正上方的目标平台时仍可能报 True，先确认是否已上台。
        if self._reached_rope_target(target_bounds, up=up):
            return True
        # 只有确认未上目标平台且仍处于攀爬状态（is_climbing=True）时，
        # 才用「方向键 + 跳」同时按住脱离（在绳子上单独按跳无效，必须带方向键）。
        for _try in range(2):
            if self._cancel_requested:
                return False
            if (self._reached_rope_target(target_bounds, up=up)
                    or not self._external_climbing()):
                return True
            pos = self._pos()
            if target_bounds:
                lo, hi = float(target_bounds[0]), float(target_bounds[1])
                mid = 0.5 * (lo + hi)
                exit_dir = (KEY_RIGHT if (pos is None or mid >= float(pos[0]))
                            else KEY_LEFT)
            else:
                exit_dir = KEY_RIGHT
            self.log("⚠️ [爬梯] 绳顶未脱离（is_climbing=True，第 %d 次 %s+跳 脱离）"
                     % (_try + 1, exit_dir))
            try:
                self.driver.swap_direction(exit_dir)
                self._sleep_hold(0.03)
                self.driver.key_down(self.jump_key)
                self._sleep_hold(CLIMB_TOP_JUMP_S)
                self.driver.key_up(self.jump_key)
                self._sleep_hold(0.06)
                self.driver.key_up(exit_dir)
                self._wait_rope_release(0.25)
            except Exception:
                pass
            finally:
                self._safe_key_up(vert, exit_dir, self.jump_key)
        if self._reached_rope_target(target_bounds, up=up):
            return True
        if self._external_climbing():
            self.log("⚠️ [爬梯] 两次脱离后仍在绳上，交上层恢复处理")
            return False
        return True

    def static_rope_grab(self, edge, from_bounds=None, to_bounds=None,
                         walk_to_rope: bool = True,
                         max_jumps: int = 3) -> bool:
        """绳下原地跳抓；walk_to_rope=False（A 贴绳原地跳）不走向绳轴，直接当前站位起跳。"""
        rope_x = float(edge.trigger_x)
        if from_bounds and not from_bounds[0] <= rope_x <= from_bounds[1]:
            self.log("⚠️ [跳抓] 绳轴在源平台外，取消原地抓兜底")
            return False
        current = self._pos()
        if (current and edge.takeoff_y is not None
                and abs((current[1] + 45.0) - edge.takeoff_y) > 70.0):
            return False

        def _best_x(pos):
            """S3：取 raw / fine_x 中离绳轴更近者（防 fine_x 与量化读数不一致时选反方向）。"""
            if pos is None:
                return None
            rx = float(pos[0])
            fx = self._fine_x(pos)
            if fx is not None and abs(float(fx) - rope_x) < abs(rx - rope_x):
                return float(fx)
            return rx

        cur_x = _best_x(current)
        # #14：对齐站位在绳轴 ±4px 内随机，不一脚钉在正中（仍在 ±12 抓绳窗内）
        _align_target = rope_x + random.uniform(-4.0, 4.0)
        if cur_x is not None and abs(cur_x - rope_x) > ROPE_ATTACH_X_TOL:
            if not self.walk_to_x(_align_target, tolerance=max(ALIGN_TOL, 6.0), timeout_sec=3.0,
                                   platform_bounds=from_bounds,
                                   safe_margin=CLIMB_EDGE_MARGIN, speed_scale=1.0):
                if self._cancel_requested or self.last_walk_priority_interrupted:
                    return False
                _fail_x = _best_x(self._pos())
                _log_x = _fail_x if _fail_x is not None else cur_x
                self.log("⚠️ [跳抓] 绳下对齐失败：x=%.1f 绳轴 %.1f（偏差 %.1fpx）"
                         % (_log_x, rope_x, _log_x - rope_x))
            current = self._pos()
            cur_x = _best_x(current)
        if walk_to_rope and cur_x is not None and abs(cur_x - rope_x) > ROPE_ATTACH_X_TOL:
            return False
        # S1（29c）：首跳在 ±12 抓绳窗内保持垂直起跳（不被推离窗）；
        # 若首跳未吸附且读数偏离绳轴 > 3px（16px 量化偏差），落地后补一次带朝绳短推方向键的重试。
        def _do_grab_jump(use_dir: Optional[str]) -> bool:
            try:
                self._sleep(random.uniform(0.10, 0.22))
                if use_dir is not None:
                    self.driver.swap_direction(use_dir)
                self.driver.key_down(KEY_UP)
                self.driver.key_down(self.jump_key)
                self._sleep_hold(JUMP_HOLD_S)
                self.driver.key_up(self.jump_key)
                if use_dir is not None:
                    self.driver.key_up(use_dir)
                reference = self._pos()
                if not self._wait_rope_attach(rope_x, reference, timeout_sec=1.05):
                    return False
                return self._finish_attached_rope(to_bounds)
            finally:
                self.driver.key_up(self.jump_key)
                self.driver.key_up(KEY_UP)
                if use_dir is not None:
                    self.driver.key_up(use_dir)

        dir_key = None
        if cur_x is not None and abs(rope_x - cur_x) > ROPE_ATTACH_X_TOL:
            dir_key = KEY_RIGHT if rope_x >= cur_x else KEY_LEFT
        if _do_grab_jump(dir_key):
            return True
        if self._cancel_requested or self.last_walk_priority_interrupted:
            return False
        # 首跳为原地垂直跳（dir_key=None）且未抓中：16px 量化格内读数差 0px 也可能真偏 ±6~8px，
        # 不再受 >3px 限制，依次向首选方向 (+Δ) 与反方向 (-Δ) 扫绳重抓。
        # 注意第 2 跳沿 first_dir 推进了 +Δ，若第 3 跳直接起跳仅推 -Δ 会退回原位 x0；
        # 因此第 3 跳起跳前先在地面沿 second_dir 轻移 ~55ms 抵消第 2 跳偏移，再起跳覆盖 x0 - Δ。
        max_jumps = max(1, int(max_jumps))
        if dir_key is None and max_jumps >= 2:
            self._wait_rope_fall_landing(timeout_sec=0.45)
            cur_after = _best_x(self._pos())
            first_dir = (KEY_RIGHT if (cur_after is not None and rope_x >= cur_after)
                         else KEY_LEFT)
            second_dir = KEY_LEFT if first_dir == KEY_RIGHT else KEY_RIGHT
            if _do_grab_jump(first_dir):
                return True
            if self._cancel_requested or self.last_walk_priority_interrupted:
                return False
            if max_jumps >= 3:
                self._wait_rope_fall_landing(timeout_sec=0.45)
                try:
                    self.driver.swap_direction(second_dir)
                    self._sleep_hold(0.055)
                finally:
                    self.driver.key_up(second_dir)
                if self._cancel_requested or self.last_walk_priority_interrupted:
                    return False
                if _do_grab_jump(second_dir):
                    return True
        if not self._cancel_requested and not self.last_walk_priority_interrupted:
            _cx_fail = _best_x(self._pos())
            self.log("⚠️ [跳抓失败] P%s->P%s 当前x=%s 绳x=%.0f 差=%s（已尝试垂直+左右扫绳）" % (
                getattr(edge, "from_id", "?"), getattr(edge, "to_id", "?"),
                ("%.0f" % _cx_fail) if _cx_fail is not None else "None",
                rope_x,
                ("%+.0fpx" % (_cx_fail - rope_x)) if _cx_fail is not None else "?"))
        return False

    @staticmethod
    def _jump_x(t: float) -> float:
        """方案-1：水平位移分段模型 x(t)=½at²(t≤t_acc)，之后 v_max·t−v_max²/(2a)。"""
        t = max(0.0, float(t))
        if JUMP_A_PUSH <= 0 or JUMP_V_MAX <= 0:
            return JUMP_VX * t
        t_acc = JUMP_V_MAX / JUMP_A_PUSH
        if t <= t_acc:
            return 0.5 * JUMP_A_PUSH * t * t
        return JUMP_V_MAX * t - JUMP_V_MAX * JUMP_V_MAX / (2.0 * JUMP_A_PUSH)

    @classmethod
    def grab_time_for(cls, dx: float) -> float:
        """方案-1：由水平距离反解抓绳时刻 t*（分段模型的解析逆）。"""
        dx = abs(float(dx))
        if JUMP_A_PUSH <= 0 or JUMP_V_MAX <= 0:
            return dx / JUMP_VX
        t_acc = JUMP_V_MAX / JUMP_A_PUSH
        d_acc = 0.5 * JUMP_A_PUSH * t_acc * t_acc
        if dx <= d_acc:
            return (2.0 * dx / JUMP_A_PUSH) ** 0.5
        return (dx + JUMP_V_MAX * JUMP_V_MAX / (2.0 * JUMP_A_PUSH)) / JUMP_V_MAX

    def _solve_takeoff_live(self, cur_x, y0, rope_x, y_top, y_bot, bounds=None):
        """视频 2:18~2:24「多轨逆包络」：枚举整条有效起跳窗，逐轨验证 + 打分选优。

        对齐视频画面：
        - 图①「有效起跳窗」：在 t∈(0, JUMP_GRAB_MAX_AIR_S] 上枚举，每条轨一个起跳点；
        - 图①「命中抓绳窗」：y(t) 必须落在 [y_top, y_bot]（公式 `y(t)∈[y_top,y_bot]`）；
        - 图①「顶点 H_max」：H = v_y0²/(2g)，顶点都够不到绳底则整条边不可行；
        - 图①「起跳高度阈值」：起跳平台与抓绳点高差必须在跳跃能力内；
        - 标题「多轨」：不再只取 apex，而是按 confidence 打分（height 0.45 /
          dist 0.30 / gate 0.25）选最优轨，距离由打分决定而非固定值。
        同侧约束：起跳点须与角色在绳的同一侧，但不再要求落在「角色与绳之间」——
        读取位置有 JUMP_OBS_LAG_S 的滞后，反解距离按 JUMP_TAKEOFF_LAG_PX 再远离绳轴，
        必要时先向远离绳方向退一点再起跳（提前起跳）。bounds=(x_min,x_max) 时限制在平台内。
        返回 (takeoff_x, t)，不可行返回 None。
        """
        try:
            cur_x = float(cur_x); y0 = float(y0)
            rope_x = float(rope_x); y_top = float(y_top); y_bot = float(y_bot)
        except (TypeError, ValueError):
            return None
        if y_bot <= y_top or abs(cur_x - rope_x) < 1e-6:
            return None
        # 视频图①「顶点 H_max」：H = v_y0²/(2g)，顶点最高只能到 y0 - H_max
        H_max = JUMP_VY0 * JUMP_VY0 / (2.0 * JUMP_G)
        if y0 - H_max > y_bot + ROPE_Y_TOL:
            return None                      # 顶点都低于绳底：物理不可行
        a = 0.5 * JUMP_G
        t_acc = JUMP_V_MAX / JUMP_A_PUSH
        side = 1.0 if rope_x > cur_x else -1.0
        dist_to_rope = abs(rope_x - cur_x)
        # 角色已贴绳（距绳 < 健康带下限+1）时不反解，交给 A（贴绳原地跳）
        if dist_to_rope < JUMP_GRAB_DX_PREF_MIN + 1.0:
            return None
        b_lo = b_hi = None
        if bounds is not None:
            try:
                b_lo = float(bounds[0]) + SAFE_MARGIN
                b_hi = float(bounds[1]) - SAFE_MARGIN
            except (TypeError, ValueError, IndexError):
                b_lo = b_hi = None
        half_span = 0.5 * (y_bot - y_top)
        pref_mid = 0.5 * (JUMP_GRAB_DX_PREF_MIN + JUMP_GRAB_DX_PREF_MAX)
        pref_half = max(1.0, 0.5 * (JUMP_GRAB_DX_PREF_MAX - JUMP_GRAB_DX_PREF_MIN))
        best = None
        t = 0.02
        while t <= JUMP_GRAB_MAX_AIR_S + JUMP_TAKEOFF_DELAY_S + 1e-9:
            _ta = max(0.0, t - JUMP_TAKEOFF_DELAY_S)
            y = y0 + JUMP_VY0 * _ta + a * _ta * _ta
            if y_top <= y <= y_bot:
                if t <= t_acc:
                    d = 0.5 * JUMP_A_PUSH * t * t
                else:
                    d = (JUMP_V_MAX * t
                         - JUMP_V_MAX * JUMP_V_MAX / (2.0 * JUMP_A_PUSH))
                tx = rope_x - side * d
                # 同侧即可（不跨绳）；tx 可落在角色身后，即先退一点再起跳
                same_side = (tx - rope_x) * (cur_x - rope_x) > 1.0
                in_bounds = True
                if b_lo is not None and b_hi is not None and b_hi > b_lo:
                    in_bounds = b_lo <= tx <= b_hi
                if same_side and in_bounds and d >= JUMP_GRAB_DX_PREF_MIN:
                    # 视频「起跳高度阈值」：高差不能超出跳跃能力
                    if y0 - y <= H_max + ROPE_Y_TOL:
                        # height 0.45：抓绳点距绳界两端的最小余量（归一化）
                        margin = min(y - y_top, y_bot - y)
                        height_score = max(0.0, min(1.0, margin / max(1.0, half_span)))
                        # dist 0.30：距离越接近健康带中点越好（避免贴绳，t* 过小）
                        dist_score = max(0.0, 1.0 - abs(d - pref_mid) / pref_half)
                        # gate 0.25：起跳点离「角色/绳」两端的富余（走位不过短也不过长）
                        gate_score = min(abs(tx - cur_x), abs(rope_x - tx)) / max(
                            1.0, 0.5 * dist_to_rope)
                        conf = (0.45 * height_score + 0.30 * dist_score
                                + 0.25 * max(0.0, min(1.0, gate_score)))
                        walk = abs(tx - cur_x)
                        key = (conf, -walk)              # 同分取走位更短者
                        if best is None or key > best[0]:
                            best = (key, tx, t)
            t += 0.01
        if best is None:
            return None
        tx, t = best[1], best[2]
        if JUMP_TAKEOFF_LAG_PX > 0.0:
            # 观测滞后补偿：读到的位置晚 v·lag，所以起跳点再远离绳轴 v·lag（提前起跳）。
            # 受绳界约束：d_cmd 不能超过「y(t*) 仍在 [y_top,y_bot] 内」的最大水平距离。
            d_now = abs(rope_x - tx)
            d_want = d_now + JUMP_TAKEOFF_LAG_PX
            d_max = 0.0
            tt = 0.02
            while tt <= JUMP_GRAB_MAX_AIR_S + JUMP_TAKEOFF_DELAY_S + 1e-9:
                _tta = max(0.0, tt - JUMP_TAKEOFF_DELAY_S)
                yy = y0 + JUMP_VY0 * _tta + a * _tta * _tta
                if y_top <= yy <= y_bot:
                    dd = ((0.5 * JUMP_A_PUSH * tt * tt) if tt <= t_acc else
                          (JUMP_V_MAX * tt
                           - JUMP_V_MAX * JUMP_V_MAX / (2.0 * JUMP_A_PUSH)))
                    if dd > d_max:
                        d_max = dd
                tt += 0.01
            d_cmd = min(d_want, d_max)
            tx_cmd = rope_x - side * d_cmd
            ok = (tx_cmd - rope_x) * (cur_x - rope_x) > 1.0
            if b_lo is not None and b_hi is not None and b_hi > b_lo:
                ok = ok and (b_lo <= tx_cmd <= b_hi)
            if ok and d_cmd >= JUMP_GRAB_DX_PREF_MIN:
                tx = tx_cmd
                t = self.grab_time_for(d_cmd)
        return tx, t

    def jump_grab(self, edge, from_bounds=None, to_bounds=None,
                  from_y: Optional[float] = None) -> bool:
        """方案-1：分段加速反解 t* + 空中闭环按 Up，并以 is_climbing 确认。"""
        if edge.trigger_x is None:
            return False
        rope_x = float(edge.trigger_x)
        # 视频 f76 + 1:00~1:29 区间卡尔曼：位置连续了，起跳点就不该在构图时定死。
        # 运行时按「当前连续位置 + 抛物线正向弹道」现场反解：角色在哪侧就在哪侧
        # 起跳，走位方向与起跳方向天然同向，绝不跨绳（实测跨绳复位会反向飞）。
        tx = None
        _grab_t = None
        # 视频 1:00~1:29：16px 量化读数会「越过」目标（原始刻度 24px vs 细绳
        # 48px 只差 1.5 格），决策若用跳格读数就会失真。起跳点必须按卡尔曼
        # 连续位置计算；取不到连续量时才退回量化 world_pos。
        _cur = self._pos()
        _fx = self._fine_x(_cur)
        if _fx is not None:
            _cur = (_fx, _cur[1] if _cur is not None else 0.0)
        if _cur is not None:
            _y0 = getattr(edge, "takeoff_y", None)
            if _y0 is None and from_y is not None:
                try:
                    _y0 = float(from_y)
                except (TypeError, ValueError):
                    _y0 = None
            if _y0 is None and from_bounds is not None:
                try:
                    _y0 = float(from_bounds[3])
                except (TypeError, ValueError, IndexError):
                    _y0 = None
            _rb = self._rope_bounds(edge)
            _ry_top = _rb[0] if _rb is not None else getattr(edge, "rope_y_top", None)
            _ry_bot = _rb[1] if _rb is not None else getattr(edge, "rope_y_bot", None)
            _sol = None
            if _y0 is not None:
                _sol = self._solve_takeoff_live(
                    _cur[0], _y0, rope_x,
                    _ry_top, _ry_bot,
                    bounds=from_bounds)
            if _sol is not None:
                tx, _grab_t = _sol
                self.log("· [跳抓] 实时反解起跳点：%.0f（当前 x=%.0f，绳 %.0f，"
                         "t*=%.3fs）"
                         % (tx, float(_cur[0]), rope_x, _grab_t))
            elif (_y0 is not None
                  and _ry_top is not None
                  and _ry_bot is not None
                  and abs(float(_cur[0]) - rope_x) < JUMP_GRAB_DX_PREF_MIN + 1.0
                  and _y0 - (JUMP_VY0 * JUMP_VY0) / (2.0 * JUMP_G)
                  <= float(_ry_bot) + ROPE_Y_TOL):
                # A（贴绳原地跳）：不走位，直接在当前站位「朝绳方向 + 上 + 跳」
                # 一起按；起跳距离 = 触发时的实际距离（0~40px），不再被拉到绳轴。
                self.log("· [跳抓] 距绳 %.0fpx 过近（抛物线窗 <%.0fpx），"
                         "改贴绳原地跳（≤%.0fpx 窗内只按上+跳，>%.0fpx 先走到绳轴对齐）"
                         % (abs(float(_cur[0]) - rope_x),
                            JUMP_GRAB_DX_PREF_MIN + 1.0,
                            ROPE_ATTACH_X_TOL, ROPE_ATTACH_X_TOL))
                return self.static_rope_grab(edge, from_bounds, to_bounds,
                                             walk_to_rope=False)
        if tx is None:
            tx = getattr(edge, "takeoff_x", None)
        if tx is None:
            self.log("· [跳抓] 无有效抛物线起跳点，退回绳下原地抓（限 2 跳）")
            return self.static_rope_grab(edge, from_bounds, to_bounds,
                                         walk_to_rope=True, max_jumps=2)
        self._last_takeoff_x = tx
        direction = KEY_RIGHT if rope_x >= tx else KEY_LEFT
        grab_t = _grab_t if _grab_t is not None else abs(rope_x - tx) / JUMP_VX
        if grab_t > JUMP_GRAB_MAX_AIR_S + JUMP_TAKEOFF_DELAY_S + 1e-6:
            return False
        # early_takeoff_x 是给「跑跳」提前起跳用的，普通跳抓传它会让走位提前
        # 收尾（实测停在 239、离目标 250 差 11px → 触发窗外放弃）。
        # 审计 A3：走到起跳点可能耗时数秒（远端起跳横跨 500px+），补一条心跳，
        # 避免这段阻塞期日志全静默、无法定位卡点。
        self.log("· [跳抓] 走到起跳点 x=%.0f（绳轴 %.0f）" % (tx, rope_x))
        if not self.walk_to_x(tx, tolerance=6.0):
            return False
        # 起跳方向交给下面的 swap_direction 瞬时切换：同方向保持按住、反方向先松
        # 后按、无键直接按——全程绕过 key_down 的 human_move_start_ms 起步延迟。
        self.last_walk_dir = None
        cur = self._pos()
        _curx = float(cur[0]) if cur is not None else None
        _fx2 = self._fine_x(cur)
        if _fx2 is not None:
            _curx = _fx2
        _rng = getattr(edge, "takeoff_x_range", None)
        _in_rng = False
        if _curx is not None and _rng:
            try:
                _rlo, _rhi = float(_rng[0]), float(_rng[1])
                if _rlo - 10.0 <= _curx <= _rhi + 10.0:
                    _in_rng = True
            except (TypeError, ValueError, IndexError):
                pass
        if _curx is not None and abs(_curx - tx) > 30.0 and not _in_rng:
            self.log("· [跳抓] 起跳点不符：实位 x=%.1f 计划 %.1f（差 %.1fpx），"
                     "放弃本次" % (_curx, tx, _curx - tx))
            return False
        # 方案-1：有效起跳窗校验——只有落在 [takeoff_x_range] 内起跳，y(t*) 才落在绳界内。
        # 实时反解成功（_grab_t 非空）时窗已按当前弹道重算，跳过构图期的静态窗。
        if _curx is not None and _rng and _grab_t is None:
            try:
                lo, hi = float(_rng[0]), float(_rng[1])
            except (TypeError, ValueError, IndexError):
                lo = hi = None
            if lo is not None:
                if hi - lo < 1.0:            # 退化成一个点：按单点 + 20px 容差
                    lo, hi = lo - 20.0, hi + 20.0
                if not (lo - 10.0 <= _curx <= hi + 10.0):
                    self.log("· [跳抓] 起跳点在有效窗 [%.0f,%.0f] 外（实位 %.1f），放弃本次"
                             % (lo, hi, _curx))
                    return False
        # 量化地图上不可能精确停在 takeoff_x（容差按档放宽），按实位重算抓绳时刻，
        # 否则 1 档误差 16px 就是 128ms 的按 Up 时机偏差，必然抓空。
        take_x = _curx if _curx is not None else tx
        # 方案-1（视频 2:00）：抓绳时刻按分段加速模型反解，而不是 Δx/匀速。
        grab_t = self.grab_time_for(rope_x - take_x)
        if grab_t > JUMP_GRAB_MAX_AIR_S + JUMP_TAKEOFF_DELAY_S:
            return False
        direction = KEY_RIGHT if rope_x >= take_x else KEY_LEFT
        # 方案-1：y(t*) 必须落在绳的竖直界内，否则说明起跳相位不对（跳了也抓不上）。
        # 这一步就是视频里「y(t*) ∈ [y_top, y_bot]」的运行时校验。
        # 垂直按离地时刻算（t* − JUMP_TAKEOFF_DELAY_S），水平按按跳时刻算。
        _ta = max(0.0, grab_t - JUMP_TAKEOFF_DELAY_S)
        _y_at = None
        _bounds = self._rope_bounds(edge)
        if edge.takeoff_y is not None:
            _y_at = float(edge.takeoff_y) + JUMP_VY0 * _ta + 0.5 * JUMP_G * _ta * _ta
        if _bounds is not None and _y_at is not None:
            _y_top, _y_bot = _bounds
            if not (_y_top - ROPE_Y_TOL <= _y_at <= _y_bot + ROPE_Y_TOL):
                self.log("· [跳抓] 跳窗不成立：y(t*)=%.0f 不在绳界 [%.0f,%.0f]（差 %.0fpx），"
                         "放弃本次" % (_y_at, _y_top, _y_bot,
                                    _y_at - min(max(_y_at, _y_top), _y_bot)))
                return False
        self.log("· [跳抓] 起跳 x=%.1f（计划 %.1f）apex=%.3fs，Δx=%.0f t*=%.3fs"
                 "（分段模型 a=%.0f vmax=%.0f）%s%s"
                 % (take_x, tx, -JUMP_VY0 / JUMP_G, rope_x - take_x, grab_t,
                    JUMP_A_PUSH, JUMP_V_MAX,
                    (" y(t*)=%.0f" % _y_at) if _y_at is not None else "",
                    (" 绳界=[%.0f,%.0f]" % _bounds) if _bounds is not None else ""))
        grabbed = False
        reference = None
        self._sample_air("pre")     # 决策时刻实位
        try:
            self.driver.swap_direction(direction)   # 瞬时切到起跳方向，无起步延迟
            self.driver.key_down(self.jump_key)
            self._sample_air("jump")  # 真正按下跳键的时刻
            jump_held = self._sleep_hold(JUMP_HOLD_S)
            self.driver.key_up(self.jump_key)
            # 2026-12-16 改（22:35~22:37 实测）：按计划时刻才按 Up 的 4 次 B 跳全没吸附，
            # 而且宿主 locator["on_rope"] 是纯几何判据，飞过绳轴也会 True → 判出假成功。
            # 改为与 A 路径一致：松跳键后立刻松方向、按住 Up 并保持全程，直到吸附/落地；
            # 空中水平速度起跳即冻结，早按 Up 不影响水平轨迹，对观测滞后/16px 量化不敏感。
            self._sample_air("air")
            self.driver.key_up(direction)
            self.driver.key_down(KEY_UP)
            self._sample_air("up")
            fx = self._fine_x()
            pos_now = self._pos()
            cur_x = fx if fx is not None else (
                float(pos_now[0]) if pos_now is not None else None)
            reference = ((cur_x, float(pos_now[1]))
                         if (cur_x is not None and pos_now is not None) else None)
            self.log("· [跳抓] 起跳后立即按住 Up 并保持（不再等时刻）：t* 计划 %.3fs"
                     % grab_t)
            if reference is not None:
                self.log("· [跳抓] 按 Up 时刻实位 x=%.1f（绳轴 %.1f，偏差 %.1fpx）"
                         % (reference[0], rope_x, reference[0] - rope_x))
            else:
                self.log("· [跳抓] 按 Up 时刻位置读数丢失（world_pos=None）")
            grabbed = self._wait_rope_attach(
                rope_x, reference, timeout_sec=max(CLIMB_GRAB_HOLD, grab_t + 1.0))
            if grabbed:
                self.log("· [跳抓] 已吸附（攀爬证据确认），继续爬向绳顶")
                return self._finish_attached_rope(to_bounds)
        finally:
            self._safe_key_up(self.jump_key, direction, KEY_UP)
        if self._cancel_requested:
            return False
        if self.last_execution.get("unexpected_platform"):
            # 已掉到第三方平台，不得用旧平台边界继续原地抓兜底
            return False
        # #14：固定 0.20s 改轮询落地（位置稳定 ≥0.10s 才继续），避免还在空中就发下一跳连蹦
        self._wait_rope_fall_landing(timeout_sec=0.6)
        if self._cancel_requested:
            return False
        if self.run_jump_grab_fallback_enabled:
            _land_pos = self._pos()
            if _land_pos is not None and abs(float(_land_pos[0]) - rope_x) > 120.0:
                self.log("· [跳抓] 落地后距绳轴过远（%.0fpx > 120px），跳过原地抓兜底"
                         % abs(float(_land_pos[0]) - rope_x))
                return False
            self.log("· [跳抓] 未抓中，落地后尝试绳下原地抓（限 2 跳兜底）")
            return self.static_rope_grab(edge, from_bounds, to_bounds, max_jumps=2)
        return False

    def rope_side_jump(self, edge, from_bounds=None, to_bounds=None) -> bool:
        """V2：先在源绳爬到 takeoff_y，再侧跳并在目标绳高度窗按 Up。"""
        if edge.takeoff_y is None or edge.trigger_x is None or edge.landing_x is None:
            return False
        current = self._pos()
        up_to_takeoff = bool(current and (current[1] + 45.0) > edge.takeoff_y)
        if not self.climb_ladder(edge.trigger_x, up=up_to_takeoff,
                                 bounds=from_bounds, stop_y=edge.takeoff_y):
            return False
        source_x = float(edge.trigger_x)
        target_x = float(edge.landing_x)
        direction = KEY_RIGHT if target_x > source_x else KEY_LEFT
        flight_t = abs(target_x - source_x) / JUMP_VX
        if flight_t > JUMP_MAX_AIR_S:
            return False
        try:
            self.driver.swap_direction(direction)   # 爬梯后 _held 为空，直接按无起步延迟
            self.driver.key_down(self.jump_key)
            jump_held = self._sleep_hold(JUMP_HOLD_S)
            self.driver.key_up(self.jump_key)
            self._sleep(max(0.0, flight_t - jump_held - 0.03))
            self.driver.key_up(direction)
            self._sleep_hold(min(0.03, flight_t))
            self.driver.key_down(KEY_UP)
            reference = self._pos()
            if not self._wait_rope_attach(
                    target_x, reference,
                    timeout_sec=max(CLIMB_GRAB_HOLD, flight_t + 1.0)):
                return False
            return self._finish_attached_rope(to_bounds)
        finally:
            self._safe_key_up(self.jump_key, direction, KEY_UP)

    def use_portal(self, edge) -> bool:
        if edge.trigger_x is None:
            return False
        if not self.walk_to_x(edge.trigger_x, tolerance=max(ALIGN_TOL, 6.0), speed_scale=1.0):
            return False
        try:
            self.driver.key_down(KEY_UP)
            # #16：Up 保持时长 0.15 固定 → 0.10~0.22 随机（仍经 humanize_hold 再右偏）
            self._sleep_hold(random.uniform(0.10, 0.22))
        finally:
            self.driver.key_up(KEY_UP)
        return self._wait_for_landing(edge, timeout_sec=1.0)

    # ---------------- 动作边分发 ----------------
    def execute_edge(self, edge, from_bounds: Optional[Tuple[float, float]] = None,
                     to_bounds: Optional[Tuple[float, float]] = None,
                     from_y: Optional[float] = None) -> bool:
        """执行并保留 VERIFY 所需的原始动作证据，不以上层超时代替结果。"""
        start = self._pos()
        self.last_walk_priority_interrupted = False
        self.last_stuck_reason = ""
        self._active_edge = edge
        # 2026-12-21：抓绳/爬绳关键阶段（起跳→吸附→到顶）置保护标志，
        # 外层攻击优先中断检查见 rope_critical 不再打断。
        self.rope_critical = str(getattr(edge, "action", "")) in DANGER_MOTION_ACTIONS
        self.last_execution = {
            "action": edge.action, "from_id": edge.from_id, "to_id": edge.to_id,
            "start_pos": start, "end_pos": None, "ok": False,
            "landing_seen": False, "drop_seen": False, "rope_seen": False,
        }
        try:
            if self.is_canceled():
                return False
            ok = bool(self._execute_edge_impl(edge, from_bounds, to_bounds, from_y))
            self.last_execution["ok"] = ok
            return ok
        except Exception as exc:
            self.last_execution["error"] = "%s: %s" % (type(exc).__name__, exc)
            raise
        finally:
            self.rope_critical = False
            if self.last_execution.get("ok"):
                self.land_protect_until = self._clock() + LAND_PROTECT_S
            end = self._pos()
            self.last_execution["end_pos"] = end
            if start is not None and end is not None:
                self.last_execution["dx"] = end[0] - start[0]
                self.last_execution["dy"] = end[1] - start[1]
            self._active_edge = None

    @staticmethod
    def _jitter_in_range(anchor: float, rng, max_jitter: float = 8.0) -> float:
        """在安全区间 rng 内对起跳/触发点做小幅随机抖动，避免像素级固定热点。"""
        if rng is None:
            return float(anchor)
        try:
            lo, hi = float(rng[0]), float(rng[1])
        except (TypeError, ValueError, IndexError):
            return float(anchor)
        if lo > hi:
            lo, hi = hi, lo
        span = hi - lo
        if span <= 4.0:
            return min(max(float(anchor), lo), hi)
        delta = min(float(max_jitter), span * 0.25)
        j_lo = max(lo, float(anchor) - delta)
        j_hi = min(hi, float(anchor) + delta)
        if j_hi <= j_lo:
            return min(max(float(anchor), lo), hi)
        return random.uniform(j_lo, j_hi)

    def _walk_into_trigger_range(self, rng, fallback_tx=None,
                                 inner_pad: float = 12.0) -> bool:
        """若当前不在触发窗安全内缩带内，走到窗内最近一侧并保证停点严格落入 [lo, hi]。"""
        lo, hi = float(rng[0]), float(rng[1])
        if lo > hi:
            lo, hi = hi, lo
        span = max(0.0, hi - lo)
        cur_pos = self._pos()
        cx = None
        if cur_pos is not None:
            _fx = self._fine_x(cur_pos)
            cx = (float(_fx)
                  if (_fx is not None and math.isfinite(float(_fx)))
                  else float(cur_pos[0]))
        tol = min(6.0, max(2.0, span * 0.25))
        in_pad = min(float(inner_pad), span * 0.25)
        _q = self._quantum()
        _stop_tol = max(
            tol,
            (_q * 0.7 if _q > 4.0 else 0.0),
            (12.0 if getattr(self, "_fine_is_continuous", False) else 0.0),
        )
        if cx is not None and math.isfinite(cx):
            if (lo + in_pad) <= cx <= (hi - in_pad):
                return True
            walk_pad = min(max(float(inner_pad), _stop_tol + 6.0), span * 0.45)
            tx = (lo + walk_pad) if cx < lo + in_pad else (hi - walk_pad)
        else:
            tx = (float(fallback_tx)
                  if fallback_tx is not None else 0.5 * (lo + hi))
            tx = min(max(tx, lo), hi)
        if self.humanize_hold is not None:
            safe_lo, safe_hi = lo + _stop_tol, hi - _stop_tol
            if safe_hi > safe_lo:
                tx = self._jitter_in_range(
                    tx, (safe_lo, safe_hi),
                    max_jitter=min(8.0, (safe_hi - safe_lo) * 0.25))
        return bool(self.walk_to_x(tx, tolerance=tol))

    def _execute_edge_impl(self, edge, from_bounds: Optional[Tuple[float, float]] = None,
                           to_bounds: Optional[Tuple[float, float]] = None,
                           from_y: Optional[float] = None) -> bool:
        """执行一条 fullmap_graph.PlatformEdge。

        from_bounds=(x_min, x_max) 为出发平台的可站立范围，爬梯扫描时夹住不踩空。
        from_y 为出发平台的 raw 表面 y（地图坐标系）：跳跃抛物线必须用 raw 高度，
        不能拿小地图吸附后的 world_pos.y（00 §2 / 01 §6.1 禁止跨坐标算术）。
        """
        act = edge.action
        self.log(f"▶ 执行 {act} P{edge.from_id}->P{edge.to_id}")
        jump_actions = {
            "JUMP_LEFT": KEY_LEFT, "JUMP_RIGHT": KEY_RIGHT,
            "JUMP_LEFT_LONG_DROP": KEY_LEFT, "JUMP_RIGHT_LONG_DROP": KEY_RIGHT,
        }
        if act in jump_actions:
            direction = jump_actions[act]
            # P1 已按 raw foothold 求出 takeoff_x/y，优先使用，禁止重新用平台平均 y 漂移。
            src_y = edge.takeoff_y if edge.takeoff_y is not None else from_y
            if src_y is None:
                pos = self._pos()
                # P2-H3: pos[1] 是身体中心，兜底还原为脚底口径（+45.0）
                src_y = (float(pos[1]) + 45.0) if pos else None
            prof = (jump_profile(src_y, edge.target_y)
                    if (src_y is not None and edge.target_y is not None) else None)
            if prof is None:
                self.log("⚠️ [跳跃] P%d->P%d 超出上跳极限，跳过"
                         % (edge.from_id, edge.to_id))
                return False
            air, travel = prof
            rng = edge.takeoff_x_range
            tx = edge.takeoff_x
            if (rng is not None and act in ("JUMP_LEFT", "JUMP_RIGHT")
                    and edge.takeoff_y is not None and edge.target_y is not None
                    and float(edge.target_y) < float(edge.takeoff_y) - 1.0):
                # 2026-12-17 #37：上升侧跳改取有效起跳窗里离目标沿最远的一端起跳，
                # 给「过沿高度」留最大裕量（不再用建图 confidence 选的贴沿点）；
                # 下降侧跳仍用原 takeoff_x（远端起跳会把落点推近目标边缘）。
                tx = float(rng[0]) if direction == KEY_RIGHT else float(rng[1])
            if tx is None and edge.landing_x is not None:
                tx = (edge.landing_x - travel if direction == KEY_RIGHT
                      else edge.landing_x + travel)
                if rng:
                    tx = min(max(tx, rng[0]), rng[1])
            elif tx is None and rng:
                tx = 0.5 * (rng[0] + rng[1])
            if tx is not None:
                if self.humanize_hold is not None and rng is not None:
                    tx = self._jitter_in_range(tx, rng, max_jitter=6.0)
                # P2-H6: 窄台侧跳按 obs_lag（~115ms）向台内回缩 early_takeoff_x，
                # 避免观测刚过 tx 时实机早已冲出平台边缘空坠。
                _spd = max(WALK_SPEED_EST, abs(float(self._fine_v or 0.0)))
                _lead_px = min(22.0, _spd * JUMP_OBS_LAG_S)
                early_tx = (float(tx) - _lead_px if direction == KEY_RIGHT
                            else float(tx) + _lead_px)
                if from_bounds is not None:
                    _fb_lo = float(from_bounds[0]) + 4.0
                    _fb_hi = float(from_bounds[1]) - 4.0
                    if _fb_hi > _fb_lo:
                        early_tx = min(max(early_tx, _fb_lo), _fb_hi)
                # P2-H6: 若角色当前已站在起跳点前方（如打完怪停在窄台右沿却要向右跳），
                # 先退到助跑线后方再正向助跑，防止量化容差下原地贴沿起跳直接冲崖。
                _cur_j = self._pos()
                if _cur_j is not None:
                    _ahead = ((direction == KEY_RIGHT and float(_cur_j[0]) > early_tx)
                              or (direction == KEY_LEFT and float(_cur_j[0]) < early_tx))
                    if _ahead:
                        _retreat_x = (early_tx - 16.0 if direction == KEY_RIGHT
                                      else early_tx + 16.0)
                        if from_bounds is not None:
                            _r_lo = float(from_bounds[0]) + 4.0
                            _r_hi = float(from_bounds[1]) - 4.0
                            if _r_hi > _r_lo:
                                _retreat_x = min(max(_retreat_x, _r_lo), _r_hi)
                        self.log("· [跳跃] 当前 x=%.0f 已超起跳线 %.0f，先退回 %.0f 再助跑"
                                 % (_cur_j[0], early_tx, _retreat_x))
                        if not self.walk_to_x(_retreat_x, tolerance=4.0,
                                              platform_bounds=from_bounds,
                                              safe_margin=0.0):
                            return False
                self.log("· [跳跃] 起跳 x=%.0f（提前量 %.0fpx→%.0f，目标落点 %.0f，air=%.2fs，travel=%.0f）"
                         % (tx, _lead_px, early_tx,
                            edge.landing_x if edge.landing_x is not None else 0,
                            air, travel))
                if not self.walk_to_x(tx, tolerance=2.0, early_takeoff_x=early_tx):
                    return False
            return self._run_jump_with_fallback(edge, direction, air, src_y,
                                                to_bounds=to_bounds)
        if act in ("WALK_LEFT", "WALK_RIGHT"):
            # 斜坡/端点相接的连续面：不跳，按住方向直接走过去
            tx = edge.landing_x if edge.landing_x is not None else edge.trigger_x
            if tx is None:
                return False
            bounds = None
            if from_bounds and to_bounds:
                bounds = (min(from_bounds[0], to_bounds[0]),
                          max(from_bounds[1], to_bounds[1]))
            elif to_bounds:
                bounds = to_bounds
            return bool(self.walk_to_x(float(tx), platform_bounds=bounds))
        if act == "JUMP_UP":
            rng = edge.trigger_x_range
            if rng:
                if not self._walk_into_trigger_range(rng, inner_pad=10.0):
                    return False
            if self.is_canceled():
                return False
            try:
                self.driver.key_down(self.jump_key)
                self._sleep_hold(JUMP_HOLD_S)
            finally:
                self.driver.key_up(self.jump_key)
            self._sleep_hold(0.20)
            return True
        if act == "DOWN_JUMP":
            rng = edge.trigger_x_range
            if rng:
                if not self._walk_into_trigger_range(
                        rng, fallback_tx=edge.trigger_x, inner_pad=12.0):
                    return False
            elif edge.trigger_x is not None:
                if not self.walk_to_x(float(edge.trigger_x)):
                    return False
            return self.down_jump(timings=getattr(edge, "down_jump_timings", None))
        if act in ("WALK_LEFT_DROP", "WALK_RIGHT_DROP"):
            if edge.landing_x is None or edge.target_y is None:
                return False
            return self.walk_off_drop(
                KEY_LEFT if act == "WALK_LEFT_DROP" else KEY_RIGHT,
                edge.trigger_x, edge.landing_x, edge.target_y)
        if act in ("CLIMB_UP", "JUMP_GRAB"):
            return self.jump_grab(edge, from_bounds, to_bounds, from_y=from_y)
        if act == "CLIMB_DOWN":
            return self.climb_ladder(edge.trigger_x, up=False,
                                     bounds=from_bounds,
                                     target_bounds=to_bounds)
        if act in ("JUMP_ROPE_LEFT", "JUMP_ROPE_RIGHT"):
            return self.rope_side_jump(edge, from_bounds, to_bounds)
        if act == "PORTAL":
            return self.use_portal(edge)
        self.log(f"⚠️ 未支持动作 {act}")
        return False


# ---------------- 兼容导出（保持外部 import 路径不变）----------------
if __name__ == "__main__":
    import sys
    sys.modules.setdefault("fullmap_motion", sys.modules[__name__])

from fullmap_patrol_fsm import (  # noqa: E402,F401
    AsyncMotionRunner,
    PatrolPhase,
    PlatformPatrolFSM,
)


def __getattr__(name: str):
    """延迟导出测试桩（MockDriver），避免与 fullmap_motion_selftest 循环导入。"""
    if name == "MockDriver":
        from fullmap_motion_selftest import MockDriver
        return MockDriver
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    from fullmap_motion_selftest import _patrol_selftest, _selftest

    _selftest()
    _patrol_selftest()
