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
WALK_SPEED_EST = 120.0   # 走位速度估计（px/s），超时按距离自适应用
WALK_POS_LOST_STOP_S = 0.4  # 走位中位置读数连续丢失超过该时长：立即松键退出（不盲按方向键）
EDGE_BLOCK_S = 0.0       # 0 = 关闭边拉黑（自订路线不拉黑，失败直接重试）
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
CLIMB_STUCK_S = 2.0      # 文档 05 §6.1：抓住后从未产生 Y 进度，2.0s 判卡死
FORCE_DROP_MAX = 4       # 单次恢复最多连续下跳层数（原 8；2026-12-20 降到 4 防连续同动作机械连按）
CLIMB_POLL_S = 0.10      # 文档 05 §4.4：爬行监控每 100ms 读取位置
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
ROPE_STUCK_S = 5.0           # 黄点连续挂在绳上超过这么久 → 主动爬到绳顶脱困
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
        self.get_is_climbing = get_is_climbing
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

    def stop(self) -> None:
        for k in (KEY_LEFT, KEY_RIGHT, KEY_UP, KEY_DOWN, self.jump_key):
            self.driver.key_up(k)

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
        self._fine_is_continuous = False
        now = self._clock()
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

    def _unexpected_platform(self) -> bool:
        """V5：执行中掉到非源/目标平台，立即中断，不等动作总超时。

        29a（2026-12-17）：加「稳定 + 贴面」门槛——下落/跳跃途中黄点穿过别的平台
        y 容差带（宿主 node_at y_tol=90）会被瞬时归到该平台（实测 P14→P19 下落途中
        world y=186 被归 P13，而 P13 面 y=155 → snapped y=110，差 76px），直接
        触发 V5 导致 18 次误判。现在要求：同一意外 pid 连续 ≥V5_STABLE_S，
        且黄点 y 真正贴在平台面上（|world_y − snapped_y| ≤ V5_FIT_Y_TOL）才判 V5。
        get_snapped_pos 未注入（单测/旧调用）时退化为原行为。
        """
        edge = self._active_edge
        if edge is None or self.get_platform_id is None:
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
        if self.get_snapped_pos is not None:
            pos = self._pos()
            try:
                snapped = self.get_snapped_pos()
            except Exception:
                snapped = None
            if not pos or not snapped or len(snapped) < 2:
                self._v5_cand = None
                return False
            # 贴面：黄点 y 真正贴在被归属平台面（snapped_y = 面 y − 45）
            if abs(float(pos[1]) - float(snapped[1])) > V5_FIT_Y_TOL:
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
        _dur = random.uniform(0.25, 0.55)
        _roll = random.random()
        _do_step = _roll < 0.80       # 80%：反向短步（20%：纯原地跳）
        _do_jump = _roll >= 0.35      # 65%：跟跳（35% 只走不跳）
        if force_combo:
            _do_step = True
            _do_jump = True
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
        if platform_bounds:
            lo = platform_bounds[0] + safe_margin
            hi = platform_bounds[1] - safe_margin
            if hi > lo:
                target_x = min(max(target_x, lo), hi)
        # 量化放宽（文档 f36）：16px 小地图上 |dx|≤3 永远不成立，控制器会左点右点
        # 变成"小碎步"。档内绝不回调，只要求落进 ±0.7 档。
        _q = self._quantum()
        if _q > 4.0:
            tolerance = max(float(tolerance), _q * 0.7)
        if arrive_jitter_px and float(arrive_jitter_px) > 0.0:
            _j = abs(float(arrive_jitter_px))
            target_x = float(target_x) + random.uniform(-_j, _j)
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
            # 05 §6.1：X/Y 位移跨度均小于 12px，持续 3.5s 才判位移停滞。
            if still_origin is None:
                still_origin = (x, pos[1], self._clock())
            elif abs(x - still_origin[0]) >= 12.0 or abs(pos[1] - still_origin[1]) >= 12.0:
                still_origin = (x, pos[1], self._clock())
            elif self._clock() - still_origin[2] >= 3.5:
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
                    if crossed_landing or elapsed >= release_after:
                        self.driver.key_up(d)
                    dropped = start is None or pos[1] - start[1] >= 3.0
                    if (dropped and min(abs(pos[1] - target_y),
                                        abs((pos[1] + 45.0) - target_y)) <= 35.0
                            and abs(pos[0] - landing_x) <= 45.0):
                        landed = True
                        break
                elif elapsed >= release_after:
                    self.driver.key_up(d)
                self._sleep(0.02)
        finally:
            self.driver.key_up(d)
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
                    if self._unexpected_platform():
                        return False
                    drop = raw_drop()
                    if drop is not None and drop >= 3.0:
                        confirmed = True
                        break
                    self._sleep(0.02)
            # 4. 滞后窗后仍无 raw Y 下落证据时，保持 DOWN 补按一次。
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
            self.driver.key_up(self.jump_key)
            self.driver.key_up(KEY_DOWN)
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
        self._sleep_hold(max(0.02, float(seconds)))
        self.driver.key_up(key)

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
        self._sleep_hold(0.05)
        self.driver.key_down(self.jump_key)
        self._sleep_hold(CLIMB_TOP_JUMP_S)
        self.driver.key_up(self.jump_key)
        self._wait_rope_release(0.20)

    def _climb_until_top(self, vert: str, max_sec: float = CLIMB_CLIMB_MAX_S) -> bool:
        """已抓住的梯子上持续按住 vert，直到 y 停滞（到顶/到底）或超时。"""
        t0 = self._clock()
        last_y = None
        still_since = None
        moved = False
        while self._clock() - t0 < max_sec:
            if self._cancel_requested:
                return False
            if self._unexpected_platform():
                return False
            if not moved and last_y is not None and self._clock() - t0 >= CLIMB_STUCK_S:
                self._mark_evidence("climb_stuck")
                self.last_stuck_reason = "爬梯2.0s无Y进度"
                self.log("⚠️ [爬梯卡死] 2.0s 无任何爬行方向 Y 进度")
                return False
            pos = self._pos()
            if pos is not None:
                y = float(pos[1])
                progress = (((last_y - y) if vert == KEY_UP else (y - last_y))
                            if last_y is not None else 0.0)
                if last_y is not None and progress >= 2.0:
                    moved = True
                    still_since = None
                elif last_y is not None and moved:
                    # 只在确认动过之后才计时停滞：刚抓住的头 0.6s 读数还是滞后的旧值，
                    # 过早计时会把刚到手的梯子松开。
                    still_since = still_since or self._clock()
                    if self._clock() - still_since >= CLIMB_STALL_S:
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
            if self._unexpected_platform():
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
                    climbed = self._climb_until_top(vert, timeout_sec)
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

    def _finish_attached_rope(self, target_bounds, up: bool = True,
                              timeout_sec: Optional[float] = None,
                              already_climbed: bool = False) -> bool:
        vert = KEY_UP if up else KEY_DOWN
        if not already_climbed:
            climbed = (self._climb_until_top(vert, timeout_sec)
                       if timeout_sec is not None else self._climb_until_top(vert))
            if not climbed:
                # S4（29c）：没爬上去（卡死或没动）都算未吸附失败，不能把空气跳当成功。
                self.driver.key_up(vert)
                return False
        self.driver.key_up(vert)
        # 爬绳到顶自然站上平台即可，不再无条件触发 _top_exit 固定跳一下；
        # 只有确认仍处于攀爬状态（is_climbing=True）时才执行脱离补跳（BUG-13）。
        for _try in range(2):
            if not self._external_climbing():
                return True
            self.log("⚠️ [爬梯] 绳顶未脱离（is_climbing=True，第 %d 次补跳）" % (_try + 1))
            try:
                self.driver.key_down(vert)
                self._sleep_hold(0.06)
                self.driver.key_up(vert)
                self._sleep_hold(0.05)
                self.driver.key_down(self.jump_key)
                self._sleep_hold(CLIMB_TOP_JUMP_S)
                self.driver.key_up(self.jump_key)
                self._wait_rope_release(0.25)
            except Exception:
                pass
            finally:
                self.driver.key_up(vert)
                self.driver.key_up(self.jump_key)
        if self._external_climbing():
            self.log("⚠️ [爬梯] 两次脱离后仍在绳上，交上层恢复处理")
            return False
        return True

    def static_rope_grab(self, edge, from_bounds=None, to_bounds=None,
                         walk_to_rope: bool = True) -> bool:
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
                if self.last_walk_priority_interrupted:
                    return False
                self.log("⚠️ [跳抓] 绳下对齐失败：x=%.1f 绳轴 %.1f（偏差 %.1fpx）"
                         % (cur_x, rope_x, cur_x - rope_x))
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
                if not self._wait_rope_attach(rope_x, reference, timeout_sec=1.6):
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
        if dir_key is None:
            self._wait_rope_fall_landing(timeout_sec=0.45)
            cur_after = _best_x(self._pos())
            first_dir = (KEY_RIGHT if (cur_after is not None and rope_x >= cur_after)
                         else KEY_LEFT)
            second_dir = KEY_LEFT if first_dir == KEY_RIGHT else KEY_RIGHT
            if _do_grab_jump(first_dir):
                return True
            if self._cancel_requested or self.last_walk_priority_interrupted:
                return False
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

    def jump_grab(self, edge, from_bounds=None, to_bounds=None) -> bool:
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
            if _y0 is None and from_bounds is not None:
                try:
                    _y0 = float(from_bounds[3])
                except (TypeError, ValueError, IndexError):
                    _y0 = None
            _sol = None
            if _y0 is not None:
                _sol = self._solve_takeoff_live(
                    _cur[0], _y0, rope_x,
                    getattr(edge, "rope_y_top", None),
                    getattr(edge, "rope_y_bot", None),
                    bounds=from_bounds)
            if _sol is not None:
                tx, _grab_t = _sol
                self.log("· [跳抓] 实时反解起跳点：%.0f（当前 x=%.0f，绳 %.0f，"
                         "t*=%.3fs）"
                         % (tx, float(_cur[0]), rope_x, _grab_t))
            elif (_y0 is not None
                  and getattr(edge, "rope_y_top", None) is not None
                  and getattr(edge, "rope_y_bot", None) is not None
                  and abs(float(_cur[0]) - rope_x) < JUMP_GRAB_DX_PREF_MIN + 1.0
                  and _y0 - (JUMP_VY0 * JUMP_VY0) / (2.0 * JUMP_G)
                  <= float(edge.rope_y_bot) + ROPE_Y_TOL):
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
            return False
        self._last_takeoff_x = tx
        direction = KEY_RIGHT if rope_x >= tx else KEY_LEFT
        grab_t = _grab_t if _grab_t is not None else abs(rope_x - tx) / JUMP_VX
        if grab_t > JUMP_GRAB_MAX_AIR_S + JUMP_TAKEOFF_DELAY_S:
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
            self.driver.key_up(self.jump_key)
            self.driver.key_up(direction)
            self.driver.key_up(KEY_UP)
        if self.last_execution.get("unexpected_platform"):
            # 已掉到第三方平台，不得用旧平台边界继续原地抓兜底
            return False
        # #14：固定 0.20s 改轮询落地（位置稳定 ≥0.10s 才继续），避免还在空中就发下一跳连蹦
        self._wait_rope_fall_landing(timeout_sec=0.6)
        if self.run_jump_grab_fallback_enabled:
            self.log("· [跳抓] 未抓中，落地后尝试绳下原地抓（单次兜底）")
            return self.static_rope_grab(edge, from_bounds, to_bounds)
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
            self.driver.key_up(self.jump_key)
            self.driver.key_up(direction)
            self.driver.key_up(KEY_UP)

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
            self.clear_cancel()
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
                _jtx = 0.5 * (float(rng[0]) + float(rng[1]))
                if self.humanize_hold is not None:
                    _jtx = self._jitter_in_range(_jtx, rng, max_jitter=10.0)
                if not self.walk_to_x(_jtx):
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
            tx = edge.trigger_x if edge.trigger_x is not None else (
                0.5 * (rng[0] + rng[1]) if rng else None)
            if tx is not None:
                if self.humanize_hold is not None and rng is not None:
                    tx = self._jitter_in_range(tx, rng, max_jitter=10.0)
                if not self.walk_to_x(tx):
                    return False
            return self.down_jump(timings=getattr(edge, "down_jump_timings", None))
        if act in ("WALK_LEFT_DROP", "WALK_RIGHT_DROP"):
            if edge.landing_x is None or edge.target_y is None:
                return False
            return self.walk_off_drop(
                KEY_LEFT if act == "WALK_LEFT_DROP" else KEY_RIGHT,
                edge.trigger_x, edge.landing_x, edge.target_y)
        if act in ("CLIMB_UP", "CLIMB_DOWN"):
            return self.climb_ladder(edge.trigger_x, up=(act == "CLIMB_UP"),
                                     bounds=from_bounds,
                                     target_bounds=to_bounds)
        if act == "JUMP_GRAB":
            return self.jump_grab(edge, from_bounds, to_bounds)
        if act in ("JUMP_ROPE_LEFT", "JUMP_ROPE_RIGHT"):
            return self.rope_side_jump(edge, from_bounds, to_bounds)
        if act == "PORTAL":
            return self.use_portal(edge)
        self.log(f"⚠️ 未支持动作 {act}")
        return False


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
            if t is not None and t.is_alive():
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
            self._thread = None
            return True, ok, err

    def cancel(self, motion, timeout_s: float = 0.15) -> bool:
        """请求立即停止当前后台动作并等待收尾；超时未退出时拒绝重复 start。"""
        with self._lock:
            t = self._thread
            running = self._running or (t is not None and t.is_alive())
            if not running and t is None:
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
        if t is not None and t.is_alive():
            t.join(timeout=max(0.01, float(timeout_s)))
        with self._lock:
            if t is not None and t.is_alive():
                # P2-B1: 旧线程仍活着时严禁清空 _thread/_running，防止重复 start 并发抢键
                self._running = True
                return False
            self._running = False
            self._finished = False
            self._thread = None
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
                 non_blocking: bool = False):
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
        self.log("[全图·阶段] %s · 黄点锁位/平台追踪启动" % PatrolPhase.OBSERVE.value)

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
        """候选平台按 (边数, cost, pid) 排序，前 3 名加权随机选一个；全部无路返回 None。

        #18：不再永远选最小 metric——前 3 名按 3/2/1 权重抽（越优越可能被选），
        让每圈巡路顺序有自然变化，不是每次一模一样的固定路线。
        随机源用独立的 _target_rng（可由构造参数 target_rng 注入做确定性测试）。
        """
        ranked = []
        for candidate in candidates:
            path = self.graph.find_path(pid, candidate, edge_penalty_fn=self._penalty)
            if not path:
                continue
            cost = sum(float(getattr(e, "cost", 0.0)) for e in path)
            metric = (len(path), round(cost * 100), int(candidate))
            ranked.append((metric, int(candidate), path))
        if not ranked:
            return None
        ranked.sort(key=lambda item: item[0])
        top = ranked[:3]
        if len(top) == 1:
            return top[0]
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
                return item
        return top[-1]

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
        self.visited.add(pid)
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
            path = self.graph.find_path(pid, explicit, edge_penalty_fn=self._penalty)
            if not path:
                self._enter_recover("无路径 P%d→P%d" % (pid, explicit), count_edge=False)
                return
            self.saved_target_pid = explicit
            self.saved_path = list(path)
        else:
            allowed = self._target_pool()
            pool = [int(p) for p in self.graph.nodes
                    if allowed is None or int(p) in allowed]
            # 动态/不可信平台暂时移出目标池（显式目标不受此限制）
            if self.dynamic_nodes:
                pool = [p for p in pool if p not in self.dynamic_nodes]
            # 拉黑平台：只从目标池排除（不作为巡路目标），拓扑不删、路径仍可路过
            _blocked = self._blocked_pids()
            if _blocked:
                pool = [p for p in pool if p not in _blocked]
            # 优先续走攻击中断前保存的原巡路路径（打完怪按原路径继续巡路）
            resumed_path = None
            _saved_t = self.saved_target_pid
            if (_saved_t is not None and int(_saved_t) != pid
                    and int(_saved_t) in pool and int(_saved_t) not in self.visited):
                # 1) 仍在原路径某个节点上 → 直接切出剩余边链，无需重新挑目标
                for _idx, _e in enumerate(self.saved_path or ()):
                    if int(_e.from_id) == pid and int(_e.to_id) in self.graph.nodes:
                        _cand = list(self.saved_path[_idx:])
                        if _cand and int(_cand[-1].to_id) == int(_saved_t):
                            resumed_path = _cand
                            break
                # 2) 战斗中被打落到路径外 → 仍朝原目标就近重规划
                if not resumed_path:
                    resumed_path = self.graph.find_path(
                        pid, int(_saved_t), edge_penalty_fn=self._penalty)
            if resumed_path:
                self.target_pid = int(_saved_t)
                path = list(resumed_path)
                self.saved_path = list(path)
            else:
                self.saved_target_pid = None
                self.saved_path = []
                candidates = [p for p in pool if p not in self.visited]
                if candidates:
                    self._whitelist_stay_logged = False
                if not candidates:
                    if allowed is not None and (not pool or (len(pool) == 1 and pid in pool)):
                        # 只勾了当前这一台且当前就在该台上：原地驻留（每 3s 复检一次勾选）
                        self.dwell_until = self._clock() + 3.0
                        if not self._whitelist_stay_logged:
                            self._whitelist_stay_logged = True
                            self._set_phase(PatrolPhase.DWELLING,
                                            "勾选平台仅 %d 个，原地驻留 3s" % len(pool))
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
                if _err is not None and not isinstance(_err, Exception):
                    raise _err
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
            obs = self.observation
            wp = obs.get("world_pos") or obs.get("snapped_pos")
            sp = obs.get("snapped_pos")
            fit = True
            if wp is not None and sp is not None:
                fit = abs(float(wp[1]) - float(sp[1])) <= V5_FIT_Y_TOL
            if fit:
                unexpected = self.current_pid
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
            self._set_phase(PatrolPhase.ARRIVED, detail)
            return
        elapsed = self._clock() - float((self.pending or {}).get(
            "verify_started", self._clock()))
        if elapsed + 1e-9 < self.verify_window:
            return
        # 2026-12-17 #37：动作已见落点（landing_seen）但 pid 归属仍停在源台（归属刷新
        # 滞后，P15→P13 实测 pid=15/13）→ 延窗等归属刷新，别立刻判失败触发安全位拉回。
        if (evidence.get("landing_seen")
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
                # 审计 A3（2026-12-19）：同一边连续失败 ≥2 次立即拉黑 EDGE_BLOCK_S，
                # 不再等三级恢复才拉黑——跳抓类动作单次失败阻塞 10s+（实测 VERIFY
                # 失败 136 次 ≈ 22 分钟空转），早拉黑早绕行。
                if EDGE_BLOCK_S > 0 and int(self.failures[key]) >= 2:
                    self.edge_block_until[key] = self._clock() + EDGE_BLOCK_S
                    reason += " · 边拉黑%.0fs" % float(EDGE_BLOCK_S)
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
        return bool(self.motion.walk_to_x(
            float(target), tolerance=ALIGN_TOL, timeout_sec=WALK_TIMEOUT,
            platform_bounds=(node.x_min, node.x_max), safe_margin=margin,
            speed_scale=0.5))

    def _recover(self) -> None:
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
                     "A* 备用绕行（累计失败 %d）" % (float(EDGE_BLOCK_S), failures))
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
                self.log("[全图·恢复] 第三级：当前平台 P%s 无下层边，跳过强制下跳"
                         % self.current_pid)
                self._level3_zero_drops = 0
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
            # 改为保留失败计数，并把反复失败的边拉黑 EDGE_BLOCK_S 秒，让寻路先换路。
            _blocked = 0
            if EDGE_BLOCK_S > 0:
                for _k, _cnt in list(self.failures.items()):
                    if int(_cnt) >= 2:
                        self.edge_block_until[_k] = self._clock() + EDGE_BLOCK_S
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
                             % (_blocked, int(EDGE_BLOCK_S)))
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
        if pending and pending.get("key"):
            self.failures.pop(pending["key"], None)
            # 到达成功：该边的失败拉黑一并解除（A3 的提前拉黑不能阻碍已成功路径）
            self.edge_block_until.pop(pending["key"], None)
        # 到达成功：清掉该平台的失败计数，动态/不可信标记一并解除（时好时坏
        # 的平台下次再累计失败会重新标记）。
        self.node_failures.pop(pid, None)
        self.dynamic_nodes.discard(pid)
        self._arrive_dir = self._direction_from_edge(
            (pending or {}).get("edge"))
        self.pending = None
        self.edge = None
        if self.saved_target_pid is not None and int(pid) == int(self.saved_target_pid):
            self.saved_target_pid = None
            self.saved_path = []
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
            # 驻留=0 时低概率在当前平台顺路多走半段路（遇怪自动打断，走完零停顿换层）
            if (self.roam_prob > 0.0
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
            self._set_phase(PatrolPhase.OBSERVE, "驻留=0，直接遍历下一平台")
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
                if _err is not None and not isinstance(_err, Exception):
                    raise _err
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
        if self._async_runner is not None:
            self._async_pos_ctx = int(pid)
            bounds = (node.x_min, node.x_max)
            def _run_pos():
                if hasattr(self.motion, "clear_cancel"):
                    self.motion.clear_cancel()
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
        """在当前平台安全区间内，朝空间更大的一侧选 35%~65% 处作为顺路多走目标。"""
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
        left_room = base - lo
        right_room = hi - base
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


# ---------------- 离线自测（Mock）----------------
class MockDriver:
    def __init__(self):
        self.pressed = set()
        self.events = []

    def key_down(self, k):
        self.pressed.add(k)
        self.events.append(("down", k))

    def key_up(self, k):
        self.pressed.discard(k)
        self.events.append(("up", k))

    def tap(self, k, d):
        self.events.append(("tap", k))

    def swap_direction(self, k):
        """模拟真机 swap_direction：瞬时切换横向方向、无起步延迟。"""
        for old in (KEY_LEFT, KEY_RIGHT):
            if old in self.pressed and old != k:
                self.pressed.discard(old)
                self.events.append(("up", old))
        if k not in self.pressed:
            self.pressed.add(k)
            self.events.append(("down", k))


class _FakeClock:
    def __init__(self):
        self.now = 0.0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


def _selftest():
    from fullmap_graph import PlatformEdge

    def expect(condition, message):
        if not condition:
            raise AssertionError(message)

    def new_mc(get_pos, climbing=None, humanize=None, platform=None,
               quantum=None, log=None):
        drv = MockDriver()
        fake = _FakeClock()
        sleeps = []

        def sleep(seconds):
            sleeps.append(float(seconds))
            fake.sleep(seconds)

        mc = MotionController(drv, get_pos, sleep=sleep, clock=fake.clock,
                              get_is_climbing=climbing, humanize_hold=humanize,
                              get_platform_id=platform, get_quantum=quantum,
                              log=log)
        return mc, drv, sleeps

    # 1. 普通闭环走位。
    pos = [0.0, 0.0]
    def walking_pos():
        if KEY_RIGHT in drv.pressed:
            pos[0] += 10.0
        elif KEY_LEFT in drv.pressed:
            pos[0] -= 10.0
        return tuple(pos)
    mc, drv, _ = new_mc(walking_pos)
    expect(mc.walk_to_x(300) and abs(pos[0] - 300) <= WALK_TOL + 10,
           "普通 walk_to_x 未到位")

    # 1s. 走位标定补样：阻塞期间每拍上报「上一拍按住的方向」（首拍尚未按键=0）。
    pos_s = [0.0, 0.0]
    drv_s = MockDriver()
    fake_s = _FakeClock()
    samples = []

    def sampler_pos():
        if KEY_RIGHT in drv_s.pressed:
            pos_s[0] += 10.0
        elif KEY_LEFT in drv_s.pressed:
            pos_s[0] -= 10.0
        return tuple(pos_s)

    mc_s = MotionController(drv_s, sampler_pos, sleep=fake_s.sleep,
                            clock=fake_s.clock,
                            walk_sampler=lambda d, ph="walk": samples.append(d))
    expect(mc_s.walk_to_x(300), "带采样回调的 walk_to_x 未到位")
    expect(len(samples) >= 5 and samples[0] == 0
           and all(d == 1 for d in samples[1:]),
           "向右走位采样应为「首拍0 + 其余+1」，实际 %r" % (samples[:8],))
    samples.clear()
    pos_s[0] = 400.0
    expect(mc_s.walk_to_x(100), "补样后的反向走位未到位")
    expect(all(d == -1 for d in samples[1:]),
           "向左走位采样应恒为 -1，实际 %r" % (samples[:8],))

    def bad_sampler(_d, _ph="walk"):
        raise RuntimeError("采样异常")

    pos_s[0] = 0.0
    mc_s2 = MotionController(drv_s, sampler_pos, sleep=fake_s.sleep,
                             clock=fake_s.clock, walk_sampler=bad_sampler)
    expect(mc_s2.walk_to_x(300), "采样回调抛异常不应影响走位到位")

    # 1b. 读数跳变造成的 dx 变号不能当"已跨越目标"（否则停在离目标很远处）。
    seq_x = [0.0, 10.0, 20.0, 90.0, 100.0, 110.0]
    idx = [0]
    def jumpy_pos():
        x = seq_x[min(idx[0], len(seq_x) - 1)]
        idx[0] += 1
        return (x, 0.0)
    mc, drv, _ = new_mc(jumpy_pos)
    expect(mc.walk_to_x(105, tolerance=2.0, timeout_sec=5.0),
           "读数跳变后应继续逼近并到位")
    expect(mc.last_walk_priority_interrupted is False, "跳变分支不应标记中断")

    # 1c. 真实跨越（新 |dx| 很小）仍要立即停，不能为修跳变而失去跨越判定。
    seq_x = [0.0, 60.0, 104.0, 111.0]
    idx = [0]
    def cross_pos():
        x = seq_x[min(idx[0], len(seq_x) - 1)]
        idx[0] += 1
        return (x, 0.0)
    mc, drv, _ = new_mc(cross_pos)
    expect(mc.walk_to_x(105, tolerance=2.0, timeout_sec=5.0),
           "真实跨越目标应判到位")

    # 1d. 跳抓起跳点偏差过大时必须放弃（不浪费一次跳跃）。
    edge_far = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=30.0,
                            takeoff_x=0.0, takeoff_y=100.0, landing_x=30.0,
                            target_y=20.0, ladder_id=1, target_ladder_id=1)
    reads = [0]
    def flaky_pos():
        reads[0] += 1
        # 首帧读数在 0（走位立即判到位），复核帧跳到 60：模拟黄点抖动
        return (0.0, 100.0) if reads[0] == 1 else (60.0, 100.0)
    mc, drv, _ = new_mc(flaky_pos)
    expect(not mc.jump_grab(edge_far), "复核实位偏离 takeoff_x 60px 时应放弃跳抓")
    expect(KEY_UP not in drv.pressed, "起跳点不符时不应按下抓绳上键")

    # 1e. 接力方向与抓绳方向相反时，必须先松开残留方向键（否则双方向同按漂移）。
    pos = [130.0, 275.0]
    def relay_pos():
        if KEY_RIGHT in drv.pressed:
            pos[0] += 10.0
        if KEY_LEFT in drv.pressed:
            pos[0] -= 10.0
        return tuple(pos)
    edge_left = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=122.0,
                             takeoff_x=155.0, takeoff_y=275.0, landing_x=122.0,
                             target_y=200.0, ladder_id=1, target_ladder_id=1)
    mc, drv, _ = new_mc(relay_pos)
    mc.climb_ladder = lambda *a, **k: True
    mc.jump_grab(edge_left)          # 从左往右走到 155，绳在左侧 122
    ev = list(drv.events)
    up_right = ev.index(("up", KEY_RIGHT)) if ("up", KEY_RIGHT) in ev else -1
    down_left = ev.index(("down", KEY_LEFT)) if ("down", KEY_LEFT) in ev else -1
    down_jump = ev.index(("down", KEY_JUMP)) if ("down", KEY_JUMP) in ev else -1
    expect(up_right >= 0 and down_jump >= 0 and up_right < down_jump,
           "反向接力残留的右方向键必须在起跳前松开")
    expect(down_left >= 0, "反向接力场景应向左起跳")

    # 2. ±3px 精走必须使用 30/45ms 占空比并松键。
    pos = [0.0, 0.0]
    def duty_pos():
        pulses = len([e for e in drv.events if e == ("up", KEY_RIGHT)])
        pos[0] = 4.0 * pulses
        return pos[0], pos[1]
    mc, drv, sleeps = new_mc(duty_pos)
    expect(mc.walk_to_x(12, tolerance=3, speed_scale=0.5), "占空比精走失败")
    expect(sleeps and max(sleeps) <= 0.010000001 and not drv.pressed,
           "30/45ms 占空比未按 10ms 轮询或松键缺失")

    # 3. 六阶段下跳时长可覆盖，raw Y 有进度时不补跳。
    pos = [0.0, 0.0]
    def down_pos():
        if KEY_DOWN in drv.pressed:
            pos[1] += 4.0
        return tuple(pos)
    mc, drv, sleeps = new_mc(down_pos)
    custom = {key: 1 + i for i, key in enumerate(DOWN_JUMP_TIMINGS)}
    expect(mc.down_jump(timings=custom), "有 raw Y 下落证据时下跳应成功")
    expect(len([e for e in drv.events if e == ("down", KEY_JUMP)]) == 1,
           "已有下落证据仍触发补跳")
    expect(all(custom[key] / 1000.0 in sleeps for key in
               ("pre_neutral_ms", "down_prep_ms", "jump_hold_ms", "post_neutral_ms")),
           "六阶段 timings_override 未生效")
    expect(KEY_DOWN not in drv.pressed and KEY_JUMP not in drv.pressed,
           "下跳结束 DOWN/Jump 未释放")

    # 4. 无 raw Y 进度时补按一次 Jump。
    mc, drv, _ = new_mc(lambda: (0.0, 0.0))
    zeros = {key: 0 for key in DOWN_JUMP_TIMINGS}
    expect(not mc.down_jump(timeout_sec=0, timings=zeros, wait_land_sec=0),
           "完全无位置进度不应伪报下跳成功")
    expect(len([e for e in drv.events if e == ("down", KEY_JUMP)]) == 2,
           "首跳无进度未执行一次补跳")

    # 5. 跑跳失败且仍在源台时，第二次改为先 Jump 后方向。
    edge = PlatformEdge(1, 2, "JUMP_RIGHT", 1.0, takeoff_x=0.0,
                        takeoff_y=0.0, landing_x=50.0, target_y=100.0)
    mc, drv, _ = new_mc(lambda: (0.0, 0.0))
    expect(not mc._run_jump_with_fallback(edge, KEY_RIGHT, 0.5, 0.0),
           "静态位置下跑跳和兜底都应报告失败")
    expect(len([e for e in drv.events if e == ("down", KEY_JUMP)]) == 2,
           "跑跳失败未进入原地跳兜底")

    # 6. 抓梯 150ms 后判 is_climbing，爬行轮询 100ms（S4 后未真正上升按未吸附失败，故模拟爬升）。
    cpos = [0.0, 100.0]
    def _climb_pos():
        if KEY_UP in drv.pressed:
            cpos[1] -= 3.0
        return tuple(cpos)
    mc, drv, sleeps = new_mc(_climb_pos,
                             lambda: KEY_UP in drv.pressed)
    expect(mc.climb_ladder(0, up=True, timeout_sec=0.2), "外部 is_climbing 未被接受")
    expect(CLIMB_GRAB_PRESS_S in sleeps and CLIMB_POLL_S in sleeps,
           "抓梯 150ms 或爬行 100ms 轮询缺失")

    # 7. 单绳跳抓：方向+Jump→计划时刻松方向按 Up→抓中继续爬。
    edge = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=30.0,
                        takeoff_x=0.0, takeoff_y=100.0, landing_x=30.0,
                        target_y=20.0, ladder_id=1, target_ladder_id=1)
    pos = [0.0, 100.0]
    def jump_grab_pos():
        if KEY_UP in drv.pressed:
            pos[0] = 30.0          # 吸附后 x 锁绳轴
            pos[1] -= 3.0
        return tuple(pos)
    mc, drv, _ = new_mc(jump_grab_pos,
                        lambda: KEY_UP in drv.pressed)
    expect(mc.jump_grab(edge), "is_climbing=True 时跳抓应成功")
    seq = [e for e in drv.events]
    expect(("down", KEY_RIGHT) in seq and ("down", KEY_JUMP) in seq
           and ("down", KEY_UP) in seq, "跳抓按键序列缺方向/Jump/Up")
    expect(seq.index(("down", KEY_RIGHT)) < seq.index(("down", KEY_JUMP))
           < seq.index(("down", KEY_UP)), "跳抓按键先后顺序错误")

    # 7b. 空中采样：只观测、不改按键序列；相位应覆盖 pre/jump/air/up。
    phases = []
    pos[0], pos[1] = 0.0, 100.0
    mc, drv, _ = new_mc(jump_grab_pos, lambda: KEY_UP in drv.pressed)
    mc.walk_sampler = lambda d, ph="walk": phases.append(ph)
    expect(mc.jump_grab(edge), "带空中采样的跳抓应成功")
    expect({"pre", "jump", "air", "up"} <= set(phases),
           "空中采样相位不全：%r" % (sorted(set(phases)),))
    expect(drv.events == seq, "空中采样改变了按键序列")

    # 7c. 视频 2:18~2:24「多轨逆包络」：运行时枚举起跳窗并打分选优。
    # 断言语义：起跳点须与角色在绳的同侧（不跨绳），且水平距离落在健康带内；
    # 观测滞后补偿后起跳点可比角色更远离绳（允许先退再跳）→ d ≥ MIN + LAG_PX。
    mc, drv, _ = new_mc(lambda: (150.0, 395.0))
    r = mc._solve_takeoff_live(150.0, 395.0, 100.0, 157.0, 387.0)
    expect(r is not None and r[0] > 100.0
           and JUMP_GRAB_DX_PREF_MIN + JUMP_TAKEOFF_LAG_PX - 0.5
           <= (r[0] - 100.0) <= JUMP_GRAB_DX_PREF_MAX + JUMP_TAKEOFF_LAG_PX + 0.5,
           "实时反解未在绳右侧取到健康带内起跳点（含滞后补偿，实得 %r）" % (r,))
    expect(r is not None
           and (r[0] - 100.0) >= JUMP_GRAB_DX_PREF_MIN + JUMP_TAKEOFF_LAG_PX,
           "起跳点未按观测滞后补偿再远离绳轴（实得 d=%.1f）"
           % ((r[0] - 100.0) if r is not None else -1.0))
    r2 = mc._solve_takeoff_live(55.0, 395.0, 100.0, 157.0, 387.0)
    expect(r2 is not None and r2[0] < 100.0
           and JUMP_GRAB_DX_PREF_MIN + JUMP_TAKEOFF_LAG_PX - 0.5
           <= (100.0 - r2[0]) <= JUMP_GRAB_DX_PREF_MAX + JUMP_TAKEOFF_LAG_PX + 0.5,
           "实时反解未在绳左侧取到健康带内起跳点（含滞后补偿，实得 %r）" % (r2,))
    # bounds：平台边界内才允许退到更远（安全裕量 SAFE_MARGIN）
    r3 = mc._solve_takeoff_live(150.0, 395.0, 100.0, 157.0, 387.0,
                                bounds=(100.0, 200.0))
    expect(r3 is not None and r3[0] <= 200.0 - SAFE_MARGIN,
           "bounds 未限制反解起跳点在平台安全裕量内（实得 %r）" % (r3,))
    # 顶点 H_max 够不到绳底：整条边物理不可行（视频图①「顶点 H_max」）
    expect(mc._solve_takeoff_live(150.0, 900.0, 100.0, 157.0, 387.0) is None,
           "起跳平台过低（顶点够不到绳底）时应判定不可行")
    # 角色在绳轴上：无法确定同向，必须返回 None
    expect(mc._solve_takeoff_live(100.0, 395.0, 100.0, 157.0, 387.0) is None,
           "角色正处绳轴时不应给出起跳点")

    # 7d. A（贴绳原地跳）：距绳过近（抛物线无反解）时改走原地抓，
    # 并按住朝绳方向 + 跳 + 上。
    near_edge = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=30.0,
                             takeoff_x=None, takeoff_y=100.0, landing_x=30.0,
                             target_y=20.0, ladder_id=1, target_ladder_id=1,
                             rope_y_top=0.0, rope_y_bot=200.0)
    npos = [35.0, 100.0]
    def near_pos():
        if KEY_UP in drv.pressed:
            npos[1] -= 3.0
        return tuple(npos)
    mc, drv, _ = new_mc(near_pos, lambda: KEY_UP in drv.pressed)
    _walk_calls = []
    _orig_walk = mc.walk_to_x
    mc.walk_to_x = lambda *a, **k: (_walk_calls.append(a), _orig_walk(*a, **k))[1]
    expect(mc.jump_grab(near_edge)
           and ("down", KEY_JUMP) in drv.events and ("down", KEY_UP) in drv.events,
           "贴绳（距绳过近）未走原地抓，或缺跳/上按键")
    expect(("down", KEY_LEFT) not in drv.events and ("down", KEY_RIGHT) not in drv.events,
           "S1：已在 ±12 抓绳窗内时不应再按方向键（会被推出窗）")
    expect(not _walk_calls, "A 贴绳原地跳在 ±12 窗内不应先走位到绳轴（实走 %r）" % (_walk_calls,))

    # 7e. S2（29c）：距绳 17px（12~41 区间）先走位对齐到 ≤12 再竖跳，不能原地竖跳（窗外必失败）。
    far_edge = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=30.0,
                            takeoff_x=None, takeoff_y=100.0, landing_x=30.0,
                            target_y=20.0, ladder_id=1, target_ladder_id=1,
                            rope_y_top=0.0, rope_y_bot=200.0)
    fpos = [47.0, 100.0]
    def far_pos():
        if KEY_UP in drv.pressed:
            fpos[1] -= 3.0
        return tuple(fpos)
    mc, drv, _ = new_mc(far_pos, lambda: KEY_UP in drv.pressed)
    _far_walk = []
    def _fake_walk_far(tx, **kw):
        _far_walk.append(tx)
        fpos[0] = tx
        return True
    mc.walk_to_x = _fake_walk_far
    expect(mc.jump_grab(far_edge) and _far_walk and abs(_far_walk[0] - 30.0) <= 4.0 + 1e-6,
           "S2：距绳 17px 应先走位到绳轴 ±4px 对齐窗内再原地跳")
    expect(("down", KEY_LEFT) not in drv.events and ("down", KEY_RIGHT) not in drv.events,
           "S2：对齐后（±12 窗内）竖跳不应再按方向键")

    # 8. 跑跳抓绳失败必须调用原地抓兜底。
    mc, drv, _ = new_mc(lambda: (0.0, 100.0))
    called = []
    mc.static_rope_grab = lambda *args: called.append(True) or True
    expect(mc.jump_grab(edge, from_bounds=(-20, 50)) and called,
           "跳抓失败未转原地抓兜底")

    # 9. 双绳侧跳先定位 takeoff_y，再按目标绳方向跳抓。
    rope_edge = PlatformEdge(1, 2, "JUMP_ROPE_RIGHT", 1.0, trigger_x=100.0,
                             takeoff_x=100.0, takeoff_y=-50.0, landing_x=150.0,
                             target_y=-111.0, ladder_id=1, target_ladder_id=2)
    pos = [100.0, -50.0]
    def rope_side_pos():
        if KEY_UP in drv.pressed:
            pos[0] = 150.0        # 抓上目标绳后 x 锁绳轴
            pos[1] -= 3.0
        return tuple(pos)
    mc, drv, _ = new_mc(rope_side_pos,
                        lambda: KEY_UP in drv.pressed)
    positioned = []
    mc.climb_ladder = lambda *args, **kwargs: positioned.append(kwargs.get("stop_y")) or True
    expect(mc.rope_side_jump(rope_edge) and positioned == [-50.0],
           "双绳侧跳未先在源绳定位 takeoff_y")
    expect(("down", KEY_RIGHT) in drv.events and ("down", KEY_UP) in drv.events,
           "双绳侧跳方向/目标抓绳键缺失")

    # 10. 同图传送：精确走位后 Up 150ms。
    portal = PlatformEdge(1, 2, "PORTAL", 0.0, trigger_x=0.0,
                          landing_x=0.0, target_y=0.0)
    mc, drv, sleeps = new_mc(lambda: (0.0, 0.0))
    expect(mc.use_portal(portal)
           and any(0.10 - 1e-9 <= v <= 0.22 + 1e-9 for v in sleeps),
           "同图 PORTAL Up 时序错误（#16 应 0.10~0.22 随机保持）")

    # 11. 自然下走：越过台沿、接近落点松方向、raw Y 到目标才成功。
    pos = [90.0, 0.0]
    def drop_pos():
        if KEY_RIGHT in drv.pressed:
            pos[0] += 10.0
        if pos[0] >= 104.0:
            pos[1] = min(200.0, pos[1] + 25.0)
        return tuple(pos)
    mc, drv, _ = new_mc(drop_pos)
    expect(mc.walk_off_drop(KEY_RIGHT, 104.0, 128.0, 200.0),
           "自然下走闭环未到目标落点")
    expect(KEY_RIGHT not in drv.pressed, "自然下走后方向键未释放")

    # 12. 攻击优先中断立即刹车。
    mc, drv, _ = new_mc(lambda: (0.0, 0.0))
    mc.priority_interrupt_checker = lambda: True
    expect(not mc.walk_to_x(1000) and mc.last_walk_priority_interrupted
           and not drv.pressed, "攻击优先中断未立即刹车")
    # 占空比按住期间也必须每 10ms 检查，不等完整 30/45ms 结束。
    mc, drv, sleeps = new_mc(lambda: (0.0, 0.0))
    interrupt_checks = []
    def delayed_interrupt():
        interrupt_checks.append(1)
        return len(interrupt_checks) >= 3
    mc.priority_interrupt_checker = delayed_interrupt
    expect(not mc.walk_to_x(20.0, speed_scale=0.5)
           and mc.last_walk_priority_interrupted and not drv.pressed
           and sleeps == [0.01], "占空比等待内未按 10ms 中断")
    # 13. 固定按键保持时长必须经宿主拟人化；松键本身仍立即执行。
    samples = []
    def human_hold(seconds):
        samples.append(float(seconds))
        return float(seconds) * 1.10
    mc, drv, sleeps = new_mc(lambda: (0.0, 0.0), humanize=human_hold)
    portal = PlatformEdge(1, 2, "PORTAL", 0.0, trigger_x=0.0,
                          landing_x=0.0, target_y=0.0)
    expect(mc.use_portal(portal) and len(samples) == 1
           and 0.10 - 1e-9 <= samples[0] <= 0.22 + 1e-9
           and any(abs(v - samples[0] * 1.10) < 1e-9 for v in sleeps),
           "PORTAL Up 保持时长未走 0.10~0.22 随机区间或绕过 humanize_hold")
    expect(not drv.pressed, "拟人化采样后 PORTAL 未立即松键")

    # 14. 30/45ms 占空比的按下与释放间隔均采样，不能只对 tap() 做表面接入。
    samples = []
    pos = [0.0, 0.0]
    mc, drv, sleeps = new_mc(duty_pos, humanize=human_hold)
    expect(mc.walk_to_x(12, tolerance=3, speed_scale=0.5),
           "拟人化占空比精走失败")
    expect(0.03 in samples and 0.045 in samples
           and sleeps and max(sleeps) <= 0.010000001,
           "30/45ms 占空比未完整采样或未按 10ms 轮询")
    expect(not drv.pressed, "拟人化占空比收尾仍有按键未释放")
    # 15. 位移停滞必须按文档 3.5s/12px，而不是旧 1.2s 单帧抖动。
    mc, drv, sleeps = new_mc(lambda: (0.0, 0.0))
    expect(not mc.walk_to_x(1000, timeout_sec=4.0)
           and mc.last_stuck_reason == "位移停滞3.5s/12px" and not drv.pressed,
           "3.5s/12px 位移停滞判据未生效")
    # 15b. 位置读数连续丢失不能盲按方向键：≥WALK_POS_LOST_STOP_S 立即松键退出。
    mc, drv, sleeps = new_mc(lambda: None)
    expect(not mc.walk_to_x(1000, timeout_sec=5.0)
           and not drv.pressed
           and "位置读数丢失" in str(mc.last_stuck_reason),
           "位置读数丢失时应松键退出而不是盲走")

    # 15c. #17 换向交给驱动转身过渡：driver 声明 handles_direction_switch 时，
    #      walk_to_x 不得先 key_up 旧方向（否则 driver._held 被清空，退化成重新起步停顿）。
    class _TurnDriver(MockDriver):
        handles_direction_switch = True

    drv_t = _TurnDriver()
    fake_t = _FakeClock()
    t_seq = [0.0, 40.0, 130.0]
    t_idx = [0]

    def turn_pos():
        x = t_seq[min(t_idx[0], len(t_seq) - 1)]
        t_idx[0] += 1
        return (x, 0.0)

    mc_t = MotionController(drv_t, turn_pos, sleep=fake_t.sleep, clock=fake_t.clock)
    mc_t.walk_to_x(100.0, tolerance=2.0, timeout_sec=0.2)
    ev_t = list(drv_t.events)
    i_down_left = ev_t.index(("down", KEY_LEFT)) if ("down", KEY_LEFT) in ev_t else -1
    i_up_right = ev_t.index(("up", KEY_RIGHT)) if ("up", KEY_RIGHT) in ev_t else 10 ** 9
    expect(i_down_left >= 0 and i_down_left < i_up_right,
           "换向应先 key_down 新方向交给驱动转身过渡，不应预先 key_up 旧方向")

    # 15d. #10 提前松键：连续位置模式下按估速提前松键，在越过目标线前先松，滑行/补按后到位。
    sim = {"x": 0.0, "released_x": None, "coast_left": 0.0}
    drv_l = MockDriver()
    clock_l = _FakeClock()
    orig_up = drv_l.key_up

    def lead_key_up(k):
        if k == KEY_RIGHT and KEY_RIGHT in drv_l.pressed and sim["released_x"] is None:
            sim["released_x"] = sim["x"]
            sim["coast_left"] = 0.05
        orig_up(k)

    drv_l.key_up = lead_key_up

    def lead_sleep(dt):
        clock_l.sleep(dt)
        if KEY_RIGHT in drv_l.pressed:
            sim["x"] += 125.0 * dt
        elif sim["coast_left"] > 0.0:
            step = min(dt, sim["coast_left"])
            sim["x"] += 125.0 * step
            sim["coast_left"] -= step

    mc_l = MotionController(
        drv_l, lambda: (round(sim["x"]), 0.0), sleep=lead_sleep, clock=clock_l.clock,
        get_fine_x=lambda: sim["x"], get_world_scale=lambda: (1.0, 1.0))
    expect(mc_l.walk_to_x(100.0, tolerance=2.0, timeout_sec=5.0)
           and sim["released_x"] is not None and sim["released_x"] < 100.0
           and not drv_l.pressed,
           "#10 提前松键：应在越过目标线前先松键滑行，而不是冲过目标线才急停")

    # 15e. #11 占空比只在最后 DUTY_FINE_PX 内启用；续按传 react=False 跳过起步反应。
    class _ReactDriver(MockDriver):
        supports_react_kw = True

        def __init__(self, xs):
            super().__init__()
            self.xs = xs
            self.up_xs = []
            self.react_flags = []

        def key_down(self, k, react=True):
            self.react_flags.append((k, bool(react)))
            super().key_down(k)

        def key_up(self, k):
            if k == KEY_RIGHT and KEY_RIGHT in self.pressed:
                self.up_xs.append(self.xs[0])
            super().key_up(k)

    xr = [0.0]
    drv_r = _ReactDriver(xr)
    fake_r = _FakeClock()

    def react_sleep(dt):
        fake_r.sleep(dt)
        if KEY_RIGHT in drv_r.pressed:
            xr[0] += 125.0 * dt

    mc_r = MotionController(drv_r, lambda: (xr[0], 0.0), sleep=react_sleep,
                            clock=fake_r.clock, get_quantum=lambda: 2.0)
    expect(mc_r.walk_to_x(60.0, tolerance=3.0, timeout_sec=3.0, speed_scale=0.5),
           "#11 长距离 speed_scale=0.5 走位未到位")
    expect(drv_r.up_xs and min(drv_r.up_xs) >= 60.0 - DUTY_FINE_PX - 2.0,
           "#11 长距离阶段不应走 30/45ms 占空比（首次松开应在距目标 %dpx 内），首次松开 x=%s"
           % (DUTY_FINE_PX, drv_r.up_xs[:1]))
    expect(drv_r.react_flags and drv_r.react_flags[0] == (KEY_RIGHT, True)
           and any(k == KEY_RIGHT and (not react) for k, react in drv_r.react_flags[1:]),
           "#11 占空比续按应传 react=False 跳过起步反应延迟")

    # 15f. #14 跳抓失败等落地：位置还在变化时不能立刻返回，稳定 ≥0.10s 才算落地。
    fake_f = _FakeClock()

    def fall_pos():
        if fake_f.clock() < 0.12:
            return (100.0, 200.0 + 500.0 * fake_f.clock())
        return (100.0, 260.0)

    mc_f = MotionController(MockDriver(), fall_pos, sleep=fake_f.sleep,
                            clock=fake_f.clock)
    expect(mc_f._wait_rope_fall_landing(timeout_sec=0.6)
           and fake_f.clock() >= 0.12 + 0.10 - 1e-6,
           "#14 跳抓失败后应等位置稳定落地（≥0.10s 不动）而不是固定 0.2s 立刻再跳")

    # 16. 执行中观察到第三平台，立即中断首边，不等 3.5s 动作超时。
    mc, drv, sleeps = new_mc(lambda: (0.0, 0.0), platform=lambda: 3)
    expect(not mc.execute_edge(edge) and mc.last_execution.get("unexpected_platform") == 3
           and not sleeps and not drv.pressed,
           "V5 意外平台未在首个执行循环立即中断")

    # 17. is_climbing=True 但 2s 无 Y 进度是卡死，不能伪报爬梯成功。
    mc, drv, _ = new_mc(lambda: (0.0, 0.0), lambda: KEY_UP in drv.pressed)
    expect(not mc.climb_ladder(0, up=True, timeout_sec=3.0)
           and mc.last_execution.get("climb_stuck") and not drv.pressed,
           "爬梯 2.0s 无 Y 进度仍被伪报成功")

    # 18. 第三级连续下跳到无下落证据为止，不无限盲按。
    mc, drv, _ = new_mc(lambda: (0.0, 0.0))
    drops = iter([True, True, False])
    mc.down_jump = lambda **kwargs: next(drops)
    expect(mc.force_drop_to_bottom() == 2, "强制下跳重置次数/停止条件错误")
    # 19. 16px 量化走位：档内偏差（<0.7 档）直接判到位，不产生任何方向点动。
    mc, drv, _ = new_mc(lambda: (96.0, 0.0), quantum=lambda: 16.0)
    expect(mc.walk_to_x(100.0, tolerance=3.0, timeout_sec=2.0),
           "量化=16 时 4px 偏差应按 0.7 档放宽判到位")
    expect(not [e for e in drv.events if e[0] == "down"],
           "量化档内偏差不应产生方向键（小碎步）")
    mc, drv, _ = new_mc(lambda: (96.0, 0.0))
    expect(not mc.walk_to_x(100.0, tolerance=3.0, timeout_sec=1.0)
           and [e for e in drv.events if e[0] == "down"],
           "无量化信息时仍须按原容差走位（不能被放宽逻辑改写）")

    # 20. 16px 量化爬梯：跳过 ±3px 精调，盲扫步长取一档，日志标注量化值。
    logs = []
    mc, drv, _ = new_mc(lambda: (300.0, 0.0), climbing=lambda: False,
                        quantum=lambda: 16.0, log=logs.append)
    walks = []
    taps = []
    mc.walk_to_x = lambda *a, **k: walks.append(k) or True
    mc._tap_dir = lambda k, s, *a, **kw: taps.append((k, float(s)))
    expect(not mc.climb_ladder(300.0, up=True, timeout_sec=1.0),
           "静态位置抓不中时爬梯应返回 False")
    expect(not walks, "量化=16 时不应再做 ±3px 占空比精调")
    # #13 起扫描点随机：方向左右皆可，步长约 1~2 档 ×0.7~1.3（16px 基准）
    expect(taps and taps[0][0] in (KEY_LEFT, KEY_RIGHT)
           and 0.7 * 16.0 / CLIMB_SPEED_EST - 1e-6 <= taps[0][1]
           <= min(0.30, 2.6 * 16.0 / CLIMB_SPEED_EST) + 1e-6,
           "量化=16 时盲扫步长应约 1~2 档（该步 %.3fs）"
           % (taps[0][1] if taps else -1.0))
    expect(any("量化=16.0px" in s and "扫描步长 16.0px" in s for s in logs),
           "爬梯未输出量化日志")

    # 21. 粗对齐已落入 CLIMB_ALIGN_TOL 时，不再额外触发 30/45ms 占空比小碎步。
    mc, drv, _ = new_mc(lambda: (307.0, 0.0), climbing=lambda: False,
                        quantum=lambda: 0.0)
    walks = []
    mc.walk_to_x = lambda *a, **k: walks.append(k) or True
    mc.climb_ladder(300.0, up=True, timeout_sec=1.0)
    expect(not walks, "已在粗对齐容差内时不应触发 30/45ms 占空比小碎步")

    # 22. 跳抓按「实位」重算抓绳时刻；B 路径起跳后立即按住 Up 并保持（不再等时刻）。
    logs = []
    pos22 = [10.0, 100.0]

    def pos22_fn():
        if KEY_UP in drv.pressed:
            pos22[0] = 30.0
            pos22[1] -= 3.0
        return tuple(pos22)

    mc, drv, _ = new_mc(pos22_fn, log=logs.append)
    mc.walk_to_x = lambda *a, **k: True
    mc._climb_until_top = lambda *a, **k: True
    edge_near = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=30.0,
                             takeoff_x=0.0, takeoff_y=100.0, landing_x=30.0,
                             target_y=20.0, ladder_id=1, target_ladder_id=1)
    expect(mc.jump_grab(edge_near), "实位偏差 10px 内应允许跳抓（吸附按攀爬轨迹确认）")
    _t_real = MotionController.grab_time_for(20.0)
    _t_plan = MotionController.grab_time_for(30.0)
    expect(any(("t*=%.3fs" % _t_real) in s for s in logs) and _t_real < _t_plan,
           "跳抓未按实位重算抓绳时刻（计划 %.3fs / 实得 %.3fs）" % (_t_plan, _t_real))
    # 22b. B 路径：松跳键后立即松方向、按住 Up 并保持全程。
    expect(any("起跳后立即按住 Up" in s for s in logs),
           "B 路径未走「起跳后立即按住 Up 并保持」")
    _ev = drv.events
    expect(("down", KEY_JUMP) in _ev and ("up", KEY_JUMP) in _ev
           and ("down", KEY_UP) in _ev
           and _ev.index(("up", KEY_JUMP)) < _ev.index(("down", KEY_UP)),
           "Up 未在松跳键后立刻按住：%r" % (_ev[:12],))
    # 22c. 假吸附：几何/外部 climbing=True 且飞过绳轴，但没真爬（y 不升、锁轴<0.25s）→ 不得判吸附。
    hit_logs = []
    hit = {"n": 0}

    def flythrough_pos():
        hit["n"] += 1
        # 两次读数在绳轴（之后离开）：贴轴时间 0.03s 远小于 0.25s
        return (30.0, 100.0) if hit["n"] in (2, 3) else (60.0, 100.0)

    mc2, drv2, _ = new_mc(flythrough_pos, climbing=lambda: True,
                          log=hit_logs.append)
    expect(not mc2._wait_rope_attach(30.0, None, timeout_sec=0.4),
           "几何 on_rope=True 但无真实攀爬证据时不得判吸附成功")
    expect(any("未吸附" in s for s in hit_logs), "未吸附时应打未吸附日志")

    # 22d. 观察-10：连续估计 _fine_x 漂出 ±12 锁定窗，但量化 raw x 贴轴且真实攀爬 → 应判吸附。
    drift_logs = []
    drv3 = MockDriver()
    fake3 = _FakeClock()
    drift_pos = [24.0, 100.0]

    def drift_pos_fn():
        if KEY_UP in drv3.pressed:
            drift_pos[1] -= 3.0
        return tuple(drift_pos)

    mc3 = MotionController(drv3, drift_pos_fn, sleep=fake3.sleep, clock=fake3.clock,
                           get_fine_x=lambda: 15.0, log=drift_logs.append)
    expect(mc3._wait_rope_attach(30.0, None, timeout_sec=0.6),
           "观察-10 回归：_fine_x 越界但 raw x 贴轴且真实攀爬时应判吸附")

    # 22e. S4（29c 假阳性）：raw 飞出窗（690 vs 绳 671）时，即便 _fine_x 仍在窗内也不得判吸附。
    fp_logs = []
    drv4 = MockDriver()
    fake4 = _FakeClock()
    fp_state = {"n": 0}

    def fp_pos():
        fp_state["n"] += 1
        n = fp_state["n"]
        if n <= 2:
            return (674.0, 100.0)
        # 被推出窗并持续横移（690→706→… 每 2 帧 +16 档），y 仍在升
        return (674.0 + 16.0 * ((n - 1) // 2), 100.0 - 3.0 * n)

    mc5 = MotionController(drv4, fp_pos, sleep=fake4.sleep, clock=fake4.clock,
                           get_fine_x=lambda: 15.0, log=fp_logs.append)
    expect(not mc5._wait_rope_attach(671.0, None, timeout_sec=0.5),
           "S4：raw 横飞出窗时不得靠滞后 fine_x 判吸附（假 rope_seen）")

    # 22f. 2026-12-17 40002：挂绳后 raw x 比 rope_x(587) 偏 −18（569）且逐档横移 602→588→569，
    # 之前 ±16 容差把真爬上绳（y 357→166）判成未吸附 → 8/8 失败死循环；
    # 放宽 ±24 + 波动 ≤12 后应吸附。
    off_logs = []
    drv6 = MockDriver()
    fake6 = _FakeClock()
    off_state = {"n": 0}
    off_seq = [602.0, 602.0, 588.0, 588.0, 588.0, 569.0]     # 逐档横移

    def off_pos():
        i = off_state["n"]
        off_state["n"] += 1
        x = off_seq[i] if i < len(off_seq) else 569.0
        return (x, 330.0 - 3.0 * i)

    mc7 = MotionController(drv6, off_pos, sleep=fake6.sleep, clock=fake6.clock,
                           log=off_logs.append)
    expect(mc7._wait_rope_attach(587.0, None, timeout_sec=1.6),
           "40002 回归：raw x 偏 −18 且逐档横移的挂绳应判吸附（±24 + 波动≤12）")


    # 23. BUG-13：绳顶未脱离时补跳两次并报失败；已脱离时不得补跳。
    stuck_logs = []
    pos = [50.0, 100.0]
    def climbing_pos():
        pos[1] -= 30.0                        # 模拟一直爬到绳顶
        return tuple(pos)
    mc, drv, _ = new_mc(climbing_pos, climbing=lambda: True,
                        log=stuck_logs.append)
    expect(not mc._finish_attached_rope((0.0, 100.0)),
           "绳顶未脱离时 _finish_attached_rope 应返回失败")
    expect(sum("绳顶未脱离" in s for s in stuck_logs) == 2,
           "绳顶未脱离未按两次补跳留痕")
    once = {"n": 0}

    def climbing_once():
        once["n"] += 1
        return once["n"] == 1

    pos2 = [50.0, 100.0]
    def climbing_pos2():
        pos2[1] -= 30.0
        return tuple(pos2)
    ok_logs = []
    mc2, drv2, _ = new_mc(climbing_pos2, climbing=climbing_once,
                          log=ok_logs.append)
    expect(mc2._finish_attached_rope((0.0, 100.0)), "补跳脱离后应判成功")
    expect(sum("绳顶未脱离" in s for s in ok_logs) == 1,
           "补跳一次即脱离时不应重复补跳")

    # 24. 方案-1：分段加速模型反解 t*（匀速 Δx/125 会把时刻算早，必然抓空）。
    _t50 = MotionController.grab_time_for(50.0)
    expect(abs(MotionController._jump_x(_t50) - 50.0) < 0.6,
           "分段模型反解不自洽：x(t*)≠Δx")
    expect(_t50 > 50.0 / JUMP_VX, "分段模型 t* 未比匀速模型更晚（起始加速段被忽略）")
    expect(MotionController.grab_time_for(2.0) < JUMP_V_MAX / JUMP_A_PUSH,
           "加速段内未走二次解 x=½at²")
    expect(MotionController.grab_time_for(80.0) > _t50, "t* 未随距离单调")

    # 25. 方案-1：y(t*) 不在绳界 [y_top,y_bot] 内时必须放弃本次（跳了也抓不上）。
    logs = []
    mc, drv, _ = new_mc(lambda: (0.0, 100.0),
                        climbing=lambda: KEY_UP in drv.pressed,
                        log=logs.append)
    mc.walk_to_x = lambda *a, **k: True
    mc._climb_until_top = lambda *a, **k: True
    edge_win = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=30.0,
                            takeoff_x=0.0, takeoff_y=100.0, landing_x=30.0,
                            target_y=-50.0, ladder_id=1, target_ladder_id=1,
                            rope_y_top=-100.0, rope_y_bot=0.0)
    expect(not mc.jump_grab(edge_win), "y(t*) 低于绳底时仍起跳")
    expect(any("跳窗不成立" in s for s in logs),
           "y(t*) 不在绳界时未打跳窗不成立日志")

    # 26. 05 §9.2：安全裕量随移速缩放（100%→25、140%→35、上限 35）。
    expect(effective_safe_margin(100) == SAFE_MARGIN, "100% 移速安全裕量应保持 25px")
    expect(effective_safe_margin(140) == SAFE_MARGIN_MAX, "140% 移速安全裕量应为 35px")
    expect(effective_safe_margin(200) == SAFE_MARGIN_MAX, "高移速安全裕量应被 35px 上限夹住")
    expect(effective_safe_margin(80) == SAFE_MARGIN, "低速时安全裕量不应低于 25px")
    # 26b. 同一个目标在 100% 与 140% 移速下，刹车边界必须不同（25 vs 35）。
    mc, drv, _ = new_mc(lambda: (275.0, 0.0))
    mc.speed_pct = 100.0
    expect(mc.walk_to_x(1000, tolerance=1.0, platform_bounds=(0.0, 300.0)),
           "100% 移速时目标应被夹到 275 并立即到位")
    expect(not any(e[0] == "down" for e in drv.events),
           "100% 移速夹到 275 后不应再按方向键")
    mc, drv, _ = new_mc(lambda: (275.0, 0.0))
    mc.speed_pct = 140.0
    mc.walk_to_x(1000, tolerance=1.0, timeout_sec=0.05,
                 platform_bounds=(0.0, 300.0))
    expect(any(e == ("down", KEY_LEFT) for e in drv.events),
           "140% 移速应把刹车边界收到 265 并向左走")

    # 27. 05 §4.1 外力位移：被撞后退时只登记 external_push 并继续逼近。
    seq = [0.0, 10.0, 20.0, 4.0, 14.0, 24.0, 34.0, 44.0, 54.0, 64.0]
    idx = [0]
    def pushed_pos():
        x = seq[min(idx[0], len(seq) - 1)]
        idx[0] += 1
        return (x, 0.0)
    mc, drv, _ = new_mc(pushed_pos)
    expect(mc.walk_to_x(60, tolerance=2.0, timeout_sec=5.0),
           "被撞后退后仍应继续逼近并到位")
    expect(mc.last_execution.get("external_push") is True,
           "反方向跨格跳变未登记 external_push 证据")
    expect(mc.last_walk_priority_interrupted is False,
           "外力诊断不应误判为攻击中断")

    # 29. 斜坡连续面 WALK_RIGHT：不按跳键，只走位到 landing_x。
    walk_targets = []
    mc, drv, _ = new_mc(lambda: (30.0, 100.0))
    mc.walk_to_x = lambda tx, **kw: (walk_targets.append(float(tx)), True)[1]
    walk_edge = PlatformEdge(1, 2, "WALK_RIGHT", 0.5, trigger_x=10.0, takeoff_x=10.0,
                             landing_x=60.0, target_y=100.0)
    expect(mc.execute_edge(walk_edge), "WALK_RIGHT 执行失败")
    expect(walk_targets and abs(walk_targets[-1] - 60.0) < 1e-6,
           "WALK_RIGHT 未走向 landing_x")
    expect(not any(e[0] in ("down", "tap") and len(e) > 1 and e[1] == mc.jump_key
                   for e in drv.events),
           "WALK_RIGHT 不应按跳跃键")

    # 30. 29a：V5 意外平台需「贴面 + 稳定」——下落途中不贴面不判，贴面 0.12s 后才判。
    v5_logs = []
    drv5 = MockDriver()
    fake5 = _FakeClock()
    v5_state = {"pid": 3, "wy": 186.0, "sy": 110.0}     # 差 76px：下落途中误归
    mc6 = MotionController(drv5, lambda: (1047.0, v5_state["wy"]),
                           sleep=fake5.sleep, clock=fake5.clock,
                           get_platform_id=lambda: v5_state["pid"],
                           get_snapped_pos=lambda: (1047.0, v5_state["sy"]),
                           log=v5_logs.append)
    mc6._active_edge = PlatformEdge(1, 2, "WALK_RIGHT_DROP", 1.0, target_y=100.0)
    expect(not mc6._unexpected_platform(),
           "29a：下落途中 y 不贴面不应判 V5（意外平台误归）")
    v5_state["wy"] = 350.0
    v5_state["sy"] = 350.0                               # 真落到台面
    expect(not mc6._unexpected_platform(),
           "29a：首次贴面只记候选，不应立即判 V5")
    fake5.sleep(0.15)
    expect(mc6._unexpected_platform(), "29a：贴面持续 ≥0.12s 应判 V5")

    # 31. #37：_wait_for_landing 必须等 x 真正进入目标平台范围（to_bounds）才判落地。
    land = {"x": 942.0, "y": 230.0}
    mc7, _drv7, _ = new_mc(lambda: (land["x"], land["y"]))
    jump_edge = PlatformEdge(15, 13, "JUMP_RIGHT", 1.0, takeoff_x=916.0,
                             takeoff_y=335.0, landing_x=950.0, target_y=275.0)
    expect(not mc7._wait_for_landing(jump_edge, timeout_sec=0.09,
                                     to_bounds=(951.0, 1299.0)),
           "#37：x 未进入目标平台范围（942<951）不应判落地")
    expect(not mc7.last_execution.get("landing_seen"),
           "#37：空中提前判 landing_seen")
    land["x"] = 974.0
    expect(mc7._wait_for_landing(jump_edge, timeout_sec=0.2,
                                 to_bounds=(951.0, 1299.0))
           and mc7.last_execution.get("landing_seen"),
           "#37：x 进入目标平台范围（974）应判落地")

    # 32. #37：普通侧跳取有效起跳窗里离目标沿最远的一端，不再用贴沿 takeoff_x。
    side_targets = []
    mc8, _drv8, _ = new_mc(lambda: (600.0, 155.0))
    mc8.walk_to_x = lambda tx, **kw: (side_targets.append(float(tx)), True)[1]
    mc8._run_jump_with_fallback = lambda *a, **kw: True
    side_edge = PlatformEdge(12, 10, "JUMP_RIGHT", 1.0, trigger_x=644.0,
                             trigger_x_range=(634.0, 644.0),
                             takeoff_x=644.0, takeoff_x_range=(634.0, 644.0),
                             takeoff_y=155.0, landing_x=706.5, target_y=95.0)
    expect(mc8.execute_edge(side_edge), "#37：侧跳执行失败")
    expect(side_targets and abs(side_targets[-1] - 634.0) < 1e-6,
           "#37：JUMP_RIGHT 应取 takeoff_x_range 离目标沿最远端 634，实际 %r" % side_targets)

    # 2026-12-21：抓绳/爬绳关键阶段（起跳→吸附→到顶）rope_critical=True，结束后复位。
    from types import SimpleNamespace as _SNS
    mc_rc, _drv_rc, _ = new_mc(lambda: (0.0, 0.0))
    _rc_seen = []
    mc_rc._execute_edge_impl = lambda edge, *a, **k: (
        _rc_seen.append(mc_rc.rope_critical) or True)
    mc_rc.execute_edge(_SNS(action="JUMP_GRAB", from_id=1, to_id=2))
    expect(_rc_seen == [True] and mc_rc.rope_critical is False,
           "rope_critical：抓绳执行期间应 True、结束复位")
    mc_rc.execute_edge(_SNS(action="WALK_RIGHT", from_id=1, to_id=2))
    expect(_rc_seen == [True, False], "rope_critical：非绳类动作不应置位")

    print("[self-test] MotionController 35 组断言全绿：走位/占空比/六阶段下跳/补跳/"
          "跑跳兜底/抓爬/跳抓/双绳/传送/恢复/掉层即停/全链路时长采样/"
          "量化容差/量化爬梯/实位重算/绳顶脱离/分段加速模型/绳界校验/"
          "移速边距缩放/外力位移诊断/走位标定补样/观察-10 吸附判据/斜坡直走/"
          "贴绳原地抓 S1-S4/29a V5 贴面/37 落地范围+离沿起跳")


def _patrol_selftest():
    from types import SimpleNamespace
    from fullmap_graph import PlatformEdge

    def expect(condition, message):
        if not condition:
            raise AssertionError(message)

    edge = PlatformEdge(1, 2, "JUMP_RIGHT", 1.0, takeoff_x=0.0,
                        takeoff_y=100.0, landing_x=50.0, target_y=100.0)
    nodes = {
        1: SimpleNamespace(x_min=-50.0, x_max=50.0, y=100.0),
        2: SimpleNamespace(x_min=20.0, x_max=120.0, y=100.0),
    }
    graph = SimpleNamespace(nodes=nodes, find_path=lambda a, b, edge_penalty_fn=None:
                            [edge] if (a, b) == (1, 2) else [])

    class PatrolMotion:
        def __init__(self, ok=True, evidence=None, interrupted=False):
            self.ok = ok
            self.evidence = dict(evidence or {})
            self.last_walk_priority_interrupted = False
            self.interrupted = interrupted
            self.executions = 0
            self.micro_calls = 0
            self.force_calls = 0
            self.walk_targets = []
            self.last_execution = {}

        def execute_edge(self, *args, **kwargs):
            self.executions += 1
            self.last_walk_priority_interrupted = self.interrupted
            self.last_execution = dict(self.evidence)
            self.last_execution["ok"] = self.ok
            return self.ok

        def walk_to_x(self, *args, **kwargs):
            self.walk_targets.append(float(args[0]))
            self.last_walk_priority_interrupted = False
            return True

        def micro_unstuck(self, *args, **kwargs):
            self.micro_calls += 1
            self.micro_dirs = list(getattr(self, "micro_dirs", [])) + [args[0] if args else None]

        def force_drop_to_bottom(self):
            self.force_calls += 1
            return 1

    def observation(pid, y=55.0, on_rope=False):
        return {"platform_id": pid, "world_pos": (50.0, y), "on_rope": on_rope}

    # 成功链：八阶段中的七个正常阶段按序留痕，VERIFY 接受目标+Y+跳跃证据。
    clock = _FakeClock()
    logs = []
    motion = PatrolMotion(evidence={"landing_seen": True, "dx": 50.0, "dy": 0.0})
    fsm = PlatformPatrolFSM(graph, motion, log=logs.append, clock=clock.clock,
                            dwell_sampler=lambda: 0.5, get_explicit_target=lambda: 2)
    expect(fsm.tick(observation(1)) == PatrolPhase.VERIFY and motion.executions == 1,
           "OBSERVE→PLAN→EXECUTE→VERIFY 未接通")
    # 链式推进（#1）：VERIFY 通过当拍继续 ARRIVED（留痕/朝向）→ 驻留采样 → POSITIONING。
    expect(fsm.tick(observation(2)) == PatrolPhase.POSITIONING,
           "目标平台/Y/动作证据齐全却未 ARRIVED→POSITIONING")
    expect(fsm._arrive_dir == 1, "ARRIVED 应记录水平到达朝向 +1")
    expect(fsm.tick(observation(2)) == PatrolPhase.DWELLING,
           "POSITIONING 后未进入 DWELLING")
    clock.sleep(0.6)
    expect(fsm.tick(observation(2)) == PatrolPhase.DWELLING,
           "显式目标到位后不应自动离台")
    phases = {line.split()[1].split("·")[0].strip() for line in logs
              if line.startswith("[全图·阶段]")}
    expect({"OBSERVE", "PLAN", "EXECUTE", "VERIFY", "ARRIVED",
            "POSITIONING", "DWELLING"}.issubset(phases),
           "正常阶段日志不完整：%r" % phases)

    # 驻留=0（默认 fullmap_dwell_s=(0,0)）：ARRIVED 后不进 POSITIONING/DWELLING，
    # 链式推进当拍直接选下一平台并执行下一段（#1：VERIFY 通过→ARRIVED→OBSERVE→PLAN→EXECUTE）。
    back_edge = PlatformEdge(2, 1, "JUMP_LEFT", 1.0, takeoff_x=100.0,
                             takeoff_y=100.0, landing_x=0.0, target_y=100.0)
    graph_z = SimpleNamespace(
        nodes=nodes,
        find_path=lambda a, b, edge_penalty_fn=None: (
            [edge] if (a, b) == (1, 2) else (
                [back_edge] if (a, b) == (2, 1) else [])))
    clock_z = _FakeClock()
    motion_z = PatrolMotion(evidence={"landing_seen": True, "dx": 50.0, "dy": 0.0})
    logs_z = []
    fsm_z = PlatformPatrolFSM(graph_z, motion_z, log=logs_z.append, clock=clock_z.clock,
                              dwell_sampler=lambda: 0.0)
    fsm_z.tick(observation(1))
    expect(fsm_z.tick(observation(2)) == PatrolPhase.VERIFY
           and motion_z.executions == 2,
           "驻留0：VERIFY 通过后应同拍链式 ARRIVED→OBSERVE→PLAN→EXECUTE 下一平台")
    expect(fsm_z.target_pid == 1 and 2 in fsm_z.visited,
           "驻留0：应选下一未访问平台 P1")
    phases_z = {line.split()[1].split("·")[0].strip() for line in logs_z
                if line.startswith("[全图·阶段]")}
    expect("POSITIONING" not in phases_z and "DWELLING" not in phases_z,
           "驻留=0 时不应走 POSITIONING/DWELLING：%r" % phases_z)

    # A+B 驻留点拟人化：默认 center 不变；arrival_bias 走 A 偏置 / B 前瞻 /
    # 去重换位 / 危险区避让 / 窄台兜底。
    nodes_dwell = {
        2: SimpleNamespace(x_min=0.0, x_max=300.0, y=100.0),
        3: SimpleNamespace(x_min=400.0, x_max=500.0, y=100.0),
    }
    edge_ab = PlatformEdge(2, 3, "JUMP_RIGHT", 1.0, trigger_x=260.0,
                           takeoff_x=260.0, landing_x=410.0, target_y=100.0)
    hazard_edges = [
        PlatformEdge(2, 3, "DOWN_JUMP", 0.2, trigger_x=40.0, target_y=200.0),
        PlatformEdge(2, 3, "PORTAL", 0.0, trigger_x=150.0),
    ]
    ladder_ab = SimpleNamespace(x=245.0, bottom_platform_id=2, top_platform_id=3)
    graph_ab = SimpleNamespace(
        nodes=nodes_dwell, ladders=[ladder_ab], edges=hazard_edges,
        find_path=lambda a, b, edge_penalty_fn=None:
        [edge_ab] if (a, b) == (2, 3) else [])

    def make_ab_fsm(motion_ab, explicit, seq):
        it_ab = iter(seq)

        def _rng(lo, hi):
            return min(max(float(next(it_ab)), lo), hi)

        fsm_ab = PlatformPatrolFSM(
            graph_ab, motion_ab, clock=_FakeClock().clock,
            dwell_sampler=lambda: 0.5, get_explicit_target=explicit,
            dwell_point_mode="arrival_bias", dwell_stay_prob=0.0, dwell_rng=_rng)
        fsm_ab.current_pid = 2
        return fsm_ab

    # 默认 center 模式：仍走平台几何中心 150。
    motion_dc = PatrolMotion()
    fsm_dc = PlatformPatrolFSM(graph_ab, motion_dc, clock=_FakeClock().clock,
                               dwell_sampler=lambda: 0.5)
    fsm_dc.current_pid = 2
    fsm_dc.observation = {"platform_id": 2, "world_pos": (80.0, 55.0)}
    fsm_dc._position()
    expect(motion_dc.walk_targets == [150.0],
           "默认 center 驻留点应为平台中心 150，实际 %r" % motion_dc.walk_targets)
    expect(PlatformPatrolFSM(graph_ab, PatrolMotion(), dwell_point_mode="bad").dwell_point_mode
           == "center", "非法驻留点模式应退回 center")

    # A：无前瞻，按到达朝向 +1 小步偏置 25px → 80+25=105。
    motion_a = PatrolMotion()
    fsm_a = make_ab_fsm(motion_a, lambda: 2, [25.0])
    fsm_a.observation = {"platform_id": 2, "world_pos": (80.0, 55.0), "vx": 40.0}
    fsm_a._position()
    expect(len(motion_a.walk_targets) == 1
           and abs(motion_a.walk_targets[0] - 105.0) < 1e-6,
           "A 到达偏置应到 80+25=105，实际 %r" % motion_a.walk_targets)

    # B：下一动作锚点 260 在前方，留余量 30px → 260-30=230；再避让梯绳 245 → 227。
    motion_b = PatrolMotion()
    fsm_b = make_ab_fsm(motion_b, lambda: None, [30.0])
    fsm_b.visited = {2}
    fsm_b.observation = {"platform_id": 2, "world_pos": (80.0, 55.0), "vx": 40.0}
    fsm_b._position()
    expect(len(motion_b.walk_targets) == 1
           and abs(motion_b.walk_targets[0] - 227.0) < 1e-6,
           "B 前瞻站位应停在 260-30=230 并避让梯绳到 227，实际 %r" % motion_b.walk_targets)

    # B 反面：下一动作在身后（锚点 20 < 到达点，到达朝向 +1）→ 不折返，仍走 A 小步 105。
    edge_back = PlatformEdge(2, 3, "JUMP_LEFT", 1.0, trigger_x=20.0,
                             takeoff_x=20.0, landing_x=10.0, target_y=100.0)
    graph_back = SimpleNamespace(
        nodes=nodes_dwell, ladders=[], edges=[],
        find_path=lambda a, b, edge_penalty_fn=None:
        [edge_back] if (a, b) == (2, 3) else [])
    motion_bk = PatrolMotion()
    it_bk = iter([25.0])
    fsm_bk = PlatformPatrolFSM(
        graph_back, motion_bk, clock=_FakeClock().clock,
        dwell_sampler=lambda: 0.5, get_explicit_target=lambda: None,
        dwell_point_mode="arrival_bias",
        dwell_rng=lambda lo, hi: min(max(float(next(it_bk)), lo), hi))
    fsm_bk.current_pid = 2
    fsm_bk.visited = {2}
    fsm_bk.observation = {"platform_id": 2, "world_pos": (80.0, 55.0), "vx": 40.0}
    fsm_bk._position()
    expect(abs(motion_bk.walk_targets[-1] - 105.0) < 1e-6,
           "下一动作在身后不应折返，仍应走 A 小步 105，实际 %r" % motion_bk.walk_targets)

    # 去重：同平台第二次驻留时前 4 次同侧采样都离上次 <20px，换到另一侧采样落到 65。
    motion_dd = PatrolMotion()
    fsm_dd = make_ab_fsm(motion_dd, lambda: 2, [25.0, 20.0, 30.0, 35.0, 18.0, 15.0])
    fsm_dd.observation = {"platform_id": 2, "world_pos": (80.0, 55.0), "vx": 40.0}
    fsm_dd._position()
    fsm_dd._position()
    expect(len(motion_dd.walk_targets) == 2
           and abs(motion_dd.walk_targets[0] - 105.0) < 1e-6
           and abs(motion_dd.walk_targets[1] - 65.0) < 1e-6,
           "重复访问应换到另一侧（105→65），实际 %r" % motion_dd.walk_targets)

    # 危险区避让：135+15=150 正好压在传送门锚点上 → 推到 150-18=132。
    motion_dg = PatrolMotion()
    fsm_dg = make_ab_fsm(motion_dg, lambda: 2, [15.0])
    fsm_dg.observation = {"platform_id": 2, "world_pos": (135.0, 55.0), "vx": 40.0}
    fsm_dg._position()
    expect(len(motion_dg.walk_targets) == 1
           and abs(motion_dg.walk_targets[0] - 132.0) < 1e-6,
           "危险区应把 150 推到 132，实际 %r" % motion_dg.walk_targets)

    # 窄台兜底：安全区宽度不足 8px → 退化平台中心 20。
    narrow_node = SimpleNamespace(x_min=0.0, x_max=40.0, y=100.0)
    expect(abs(fsm_a._dwell_target_x(7, narrow_node) - 20.0) < 1e-6,
           "窄台应退化到平台中心 20")

    # A+ 原地驻留：无前瞻且 stay 采样 0.1<0.3 命中 → 直接驻留到达点 80，不挪步。
    motion_st = PatrolMotion()
    it_st = iter([0.1])
    fsm_st = PlatformPatrolFSM(
        graph_back, motion_st, clock=_FakeClock().clock,
        dwell_sampler=lambda: 0.5, get_explicit_target=lambda: None,
        dwell_point_mode="arrival_bias", dwell_stay_prob=0.3,
        dwell_rng=lambda lo, hi: min(max(float(next(it_st)), lo), hi))
    fsm_st.current_pid = 2
    fsm_st.visited = {2}
    fsm_st.observation = {"platform_id": 2, "world_pos": (80.0, 55.0), "vx": 40.0}
    fsm_st._position()
    expect(motion_st.walk_targets == [80.0],
           "原地驻留概率命中时应直接驻留到达点 80，实际 %r" % motion_st.walk_targets)
    # stay 采样 0.9>=0.3 未命中 → 仍走 A 小步 105（序列 [0.9, 25.0]）。
    motion_st2 = PatrolMotion()
    it_st2 = iter([0.9, 25.0])
    fsm_st2 = PlatformPatrolFSM(
        graph_back, motion_st2, clock=_FakeClock().clock,
        dwell_sampler=lambda: 0.5, get_explicit_target=lambda: None,
        dwell_point_mode="arrival_bias", dwell_stay_prob=0.3,
        dwell_rng=lambda lo, hi: min(max(float(next(it_st2)), lo), hi))
    fsm_st2.current_pid = 2
    fsm_st2.visited = {2}
    fsm_st2.observation = {"platform_id": 2, "world_pos": (80.0, 55.0), "vx": 40.0}
    fsm_st2._position()
    expect(len(motion_st2.walk_targets) == 1
           and abs(motion_st2.walk_targets[0] - 105.0) < 1e-6,
           "原地驻留概率未命中时应走 A 小步 105，实际 %r" % motion_st2.walk_targets)

    # 白名单单平台：_peek_next_edge 不应退回全图候选（真实 _plan 是原地驻留复检勾选）。
    whitelist_nodes = {2: SimpleNamespace(x_min=0.0, x_max=300.0, y=100.0)}
    graph_wl = SimpleNamespace(
        nodes=whitelist_nodes, ladders=[], edges=[],
        find_path=lambda a, b, edge_penalty_fn=None: [])
    fsm_wl = PlatformPatrolFSM(
        graph_wl, PatrolMotion(), clock=_FakeClock().clock,
        get_target_pids=lambda: [2])
    fsm_wl.current_pid = 2
    expect(fsm_wl._peek_next_edge(2) is None,
           "白名单仅当前平台时 _peek_next_edge 应返回 None（不回退全图前瞻）")

    # 下跳只有目标平台/Y、没有下落证据时，0.3s 后必须失败并进 RECOVER。
    down_edge = PlatformEdge(1, 2, "DOWN_JUMP", 0.18, target_y=150.0)
    down_graph = SimpleNamespace(nodes=nodes, find_path=lambda a, b, edge_penalty_fn=None:
                                 [down_edge])
    clock = _FakeClock()
    motion = PatrolMotion(evidence={"landing_seen": False, "drop_seen": False,
                                    "dx": 0.0, "dy": 0.0})
    fsm = PlatformPatrolFSM(down_graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))
    clock.sleep(0.31)
    expect(fsm.tick(observation(2, y=105.0)) == PatrolPhase.RECOVER
           and len(fsm.failures) == 1,
           "VERIFY 只认平台/Y、漏掉下跳动作证据")
    clock.sleep(0.31)
    expect(fsm.tick(observation(2, y=105.0)) == PatrolPhase.OBSERVE,
           "RECOVER 后未回到最新位置重算入口")

    # 执行器 False 不静默等 3.5s；VERIFY 窗口仍按 0.2~0.4s 参数化。
    clock = _FakeClock()
    motion = PatrolMotion(ok=False)
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock, verify_window=0.2,
                            get_explicit_target=lambda: 2)
    expect(fsm.tick(observation(1)) == PatrolPhase.VERIFY,
           "execute_ok=False 未留下 VERIFY 证据")
    clock.sleep(0.21)
    expect(fsm.tick(observation(1)) == PatrolPhase.RECOVER,
           "执行失败未在 VERIFY 窗口进入 RECOVER")
    expect(PlatformPatrolFSM(graph, motion, verify_window=0.01).verify_window == 0.2
           and PlatformPatrolFSM(graph, motion, verify_window=2).verify_window == 0.4,
           "VERIFY 参数未夹紧到 0.2~0.4s")

    # 攻击优先中断直接回到 OBSERVE，不增加边失败，不进入恢复死循环。
    motion = PatrolMotion(ok=False, interrupted=True)
    fsm = PlatformPatrolFSM(graph, motion, clock=_FakeClock().clock,
                            get_explicit_target=lambda: 2)
    expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE and not fsm.failures,
           "攻击中断被误记为动作边失败")
    # P4：首次失败安全位重试 → 同边第二次拓扑绕行 → 第三次强制重置。
    global EDGE_BLOCK_S
    _orig_edge_block_s = EDGE_BLOCK_S
    EDGE_BLOCK_S = 30.0
    try:
        clock = _FakeClock()
        motion = PatrolMotion(ok=False)
        graph.find_path = lambda a, b, edge_penalty_fn=None: [edge]
        fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                                get_explicit_target=lambda: 2)
        fsm.tick(observation(1))
        clock.sleep(0.31)
        expect(fsm.tick(observation(1)) == PatrolPhase.RECOVER, "首次失败未进 RECOVER")
        expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE
               and motion.micro_calls == 1 and len(motion.walk_targets) == 1
               and abs(motion.walk_targets[0] - 0.0) <= 5.0 + 1e-6,
               "第一级未执行微动作 + takeoff 安全位重试（#15 安全位 ±5px 抖动）")
        expect(motion.micro_dirs and motion.micro_dirs[0] in (KEY_LEFT, KEY_RIGHT),
               "#15 恢复微动作应带朝平台中心的安全方向")
        fsm.tick(observation(1))
        clock.sleep(0.31)
        fsm.tick(observation(1))
        expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE
               and fsm.recovery_level == 2 and motion.micro_calls == 1
               and fsm._penalty(edge) == 1e6,
               "同边失败>=2 未升级第二级（A3：第二次失败即拉黑该边）")
        graph.find_path = lambda a, b, edge_penalty_fn=None: []
        fsm.tick(observation(1))
        expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE
               and motion.force_calls == 1 and fsm.failures
               and fsm.edge_block_until and fsm._penalty(edge) >= 1e6,
               "备用路径仍失败后未执行第三级强制重置（并拉黑反复失败的边）")
    finally:
        EDGE_BLOCK_S = _orig_edge_block_s

    # V5：意外平台立即 RECOVER，下一拍按第一级重算（不再强抬到第二级），且不做源台微动作。
    clock = _FakeClock()
    motion = PatrolMotion(ok=False, evidence={"unexpected_platform": 3})
    graph.find_path = lambda a, b, edge_penalty_fn=None: [edge]
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))
    expect(fsm.tick(observation(3)) == PatrolPhase.RECOVER,
           "意外平台未在 VERIFY 当帧被截获")
    expect(fsm.tick(observation(3)) == PatrolPhase.OBSERVE
           and fsm.recovery_level == 1 and motion.micro_calls == 0,
           "掉层后仍等待超时或错误执行源台第一级微动作")

    # 29a：意外平台必须「贴面」才算掉层——下落途中 y 不贴面的误归不算 V5。
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, evidence={"landing_seen": True, "dx": 50.0, "dy": 50.0})
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))                               # VERIFY
    obs_fall = {"platform_id": 3, "world_pos": (1047.0, 186.0),
                "snapped_pos": (1047.0, 110.0)}             # 差 76px：下落途中误归
    expect(fsm.tick(obs_fall) == PatrolPhase.VERIFY,
           "29a：下落途中不贴面的意外平台不应立即判 V5")
    # 贴面的意外平台仍立即 V5
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, evidence={"landing_seen": True, "dx": 50.0, "dy": 50.0})
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))
    obs_land = {"platform_id": 3, "world_pos": (1047.0, 350.0),
                "snapped_pos": (1047.0, 350.0)}
    expect(fsm.tick(obs_land) == PatrolPhase.RECOVER,
           "29a：贴面的意外平台应仍立即 V5")

    # 29b：攻击优先中断后加冷却——不会同秒 PLAN→EXECUTE 反复瞬断。
    # （interrupt_observe_s 给极小值(0.01)时仍由 0.35s 冷却下限兜底；
    #   2026-12-20：配置为 (0,0) 表示完全不等观察/冷却，见下。）
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, interrupted=True)
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2,
                            interrupt_observe_s=(0.01, 0.01))
    expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE and motion.executions == 1
           and not fsm.failures,
           "29b：中断后应回 OBSERVE 且不计边失败")
    expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE and motion.executions == 1,
           "29b：冷却期内不应立刻重新 PLAN/EXECUTE（风暴）")
    clock.sleep(0.36)
    fsm.tick(observation(1))
    expect(motion.executions == 2, "29b：冷却结束后应恢复重试")
    # 2026-12-20：(0,0) 观察/冷却全部去掉 → 中断后下一拍立刻可重算
    clock0 = _FakeClock()
    motion0 = PatrolMotion(ok=True, interrupted=True)
    fsm0 = PlatformPatrolFSM(graph, motion0, clock=clock0.clock,
                             get_explicit_target=lambda: 2,
                             interrupt_observe_s=(0.0, 0.0))
    fsm0.tick(observation(1))
    fsm0.tick(observation(1))
    expect(motion0.executions == 2,
           "中断观察=(0,0)：下一拍应立刻重新执行（不等观察/冷却）")

    # 拟人化观察停顿（默认 (1.2,2.2)s，取 1.2 压缩时间预算防触发 3.5s 停滞判定）：
    # 中断后 0.5s 仍不重算；超过停顿时长后恢复。
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, interrupted=True)
    it_obs = iter([1.2, 1.2, 1.2, 1.2, 1.2])
    fsm = PlatformPatrolFSM(
        graph, motion, clock=clock.clock, get_explicit_target=lambda: 2,
        dwell_rng=lambda lo, hi: min(max(float(next(it_obs)), lo), hi))
    expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE and motion.executions == 1,
           "观察停顿：中断后应回 OBSERVE")
    clock.sleep(0.5)
    expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE and motion.executions == 1,
           "观察停顿：0.5s 不应立刻重新 PLAN（停顿=1.2s）")
    clock.sleep(0.8)      # 累计 1.3s > 1.2s 停顿
    fsm.tick(observation(1))
    expect(motion.executions == 2, "观察停顿：超过停顿时长后应恢复重试")
    # note_combat_end：战斗接管结束也按同一观察停顿延迟重算。
    fsm.note_combat_end()
    clock.sleep(0.5)
    fsm.tick(observation(1))
    expect(motion.executions == 2, "note_combat_end：0.5s 内不应重新 PLAN")
    clock.sleep(0.8)      # 累计 1.3s > 1.2s 停顿
    fsm.tick(observation(1))
    expect(motion.executions == 3, "note_combat_end：观察结束后应恢复重试")

    # 2026-12-21：战斗接管暂停 VERIFY 计时 + 抓绳(rope_seen) 被接管干扰不算失败（不移出平台）。
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, evidence={"rope_seen": True})
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))                       # PLAN→EXECUTE→VERIFY
    expect(fsm.phase == PatrolPhase.VERIFY, "combat pause：未进入 VERIFY")
    fsm.note_combat_start()
    clock.sleep(5.0)                               # 模拟战斗接管 5s（角色被带走/掉回 P1）
    fsm.note_combat_end()
    expect(fsm.tick(observation(1)) == PatrolPhase.VERIFY and not fsm.failures,
           "combat pause：接管结束当拍不应立刻判 VERIFY 失败（计时应被暂停）")
    clock.sleep(0.35)
    expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE and not fsm.failures
           and not fsm.node_failures and not fsm.dynamic_nodes,
           "combat exempt：rope_seen + 接管干扰回原台应不计失败、不移出平台")

    # 31a：当前平台未知（pid=None）不算失败——先等归属不升恢复；连续 3s 未知才兜底恢复。
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, evidence={"landing_seen": True, "dx": 50.0, "dy": 0.0})
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    obs_none = {"platform_id": None, "world_pos": (50.0, 55.0)}
    expect(fsm.tick(obs_none) == PatrolPhase.OBSERVE and motion.executions == 0
           and fsm.recovery_level == 0 and not fsm.failures,
           "31a：当前平台未知时应等待归属，不 PLAN/EXECUTE、不升恢复")
    clock.sleep(PID_UNKNOWN_WAIT_S + 0.01)  # 快速重试：等一轮 PID_UNKNOWN_WAIT_S 后归属恢复
    expect(fsm.tick(observation(1)) == PatrolPhase.VERIFY and motion.executions == 1,
           "31a：等待归属后拿到合法平台应继续执行")
    clock2 = _FakeClock()
    motion2 = PatrolMotion(ok=True)
    fsm2 = PlatformPatrolFSM(graph, motion2, clock=clock2.clock,
                             get_explicit_target=lambda: 2)
    for _i in range(4):
        fsm2.tick({"platform_id": None, "world_pos": (50.0 + 25.0 * _i, 55.0)})
        clock2.sleep(1.01)
    expect(fsm2.phase == PatrolPhase.RECOVER
           and "当前平台未知" in str(fsm2.recovery_reason),
           "31a：连续 3s 平台未知仍未兜底进恢复")

    # 换边归零：边 A 失败 1 次（一级）后，改走另一条边 B 首次失败仍应只走一级，不继承升级。
    clock = _FakeClock()
    motion = PatrolMotion(ok=False)
    edge_b = PlatformEdge(1, 2, "DOWN_JUMP", 1.0, takeoff_x=0.0,
                          takeoff_y=100.0, landing_x=50.0, target_y=100.0)
    g_switch = SimpleNamespace(nodes=nodes,
                               find_path=lambda a, b, edge_penalty_fn=None: [edge])
    fsm = PlatformPatrolFSM(g_switch, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))
    clock.sleep(0.31)
    fsm.tick(observation(1))                  # RECOVER 边 A 失败 1
    fsm.tick(observation(1))                  # 第一级
    expect(fsm.recovery_level == 1 and motion.micro_calls == 1,
           "首次失败后应停在一级")
    g_switch.find_path = lambda a, b, edge_penalty_fn=None: [edge_b]
    fsm.tick(observation(1))                  # 换边 B 规划
    clock.sleep(0.31)
    fsm.tick(observation(1))                  # RECOVER 边 B 失败 1
    fsm.tick(observation(1))                  # 仍应是一级
    expect(fsm.recovery_level == 1 and motion.micro_calls == 2,
           "换到新边后首次失败继承了旧的恢复等级（应归零走一级）")

    # 三级恢复减负：当前平台无下层边时跳过强制下跳；且不清空 visited 遍历进度。
    clock = _FakeClock()
    motion = PatrolMotion(ok=False)
    g_nodrop = SimpleNamespace(nodes=nodes, edges=[edge],
                               find_path=lambda a, b, edge_penalty_fn=None: [edge])
    fsm = PlatformPatrolFSM(g_nodrop, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.visited.add(7)
    fsm.tick(observation(1))
    clock.sleep(0.31)
    fsm.tick(observation(1))
    fsm.tick(observation(1))                  # 一级
    fsm.tick(observation(1))
    clock.sleep(0.31)
    fsm.tick(observation(1))
    fsm.tick(observation(1))                  # 二级
    expect(fsm.recovery_level == 2, "同边第二次失败应升二级")
    g_nodrop.find_path = lambda a, b, edge_penalty_fn=None: []
    fsm.tick(observation(1))                  # PLAN 无路径 → RECOVER
    fsm.tick(observation(1))                  # 三级
    expect(motion.force_calls == 0,
           "当前平台无下层边时不应执行强制下跳（force_drop_to_bottom）")
    expect(7 in fsm.visited,
           "三级恢复把 visited 清空了（应保留遍历进度）")

    # 巡逻观察态 3.5s/12px 卡死；驻留不计位移停滞。
    clock = _FakeClock()
    fsm = PlatformPatrolFSM(graph, PatrolMotion(), clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.stall_origin = (50.0, 55.0, 0.0)
    clock.sleep(3.6)
    expect(fsm.tick(observation(1)) == PatrolPhase.RECOVER
           and "3.5s" in fsm.recovery_reason,
           "巡逻态 3.5s/12px 停滞未判卡死")
    # BUG-11 回归：JUMP_GRAB 的 target_y 是「抓绳高度 grab_y」（实测 322.4），
    # 判 y 必须改用目标节点面 y；否则爬顶成功（y=106）会被判 y=bad。
    grab_edge = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=50.0,
                             takeoff_x=0.0, takeoff_y=100.0, landing_x=50.0,
                             target_y=322.0, ladder_id=1, target_ladder_id=1)
    grab_graph = SimpleNamespace(
        nodes=nodes,
        find_path=lambda a, b, edge_penalty_fn=None: (
            [grab_edge] if (a, b) == (1, 2) else []))
    grab_clock = _FakeClock()
    grab_motion = PatrolMotion(evidence={"rope_seen": True, "dx": 0.0, "dy": 0.0})
    grab_fsm = PlatformPatrolFSM(grab_graph, grab_motion, log=[].append,
                                 clock=grab_clock.clock,
                                 dwell_sampler=lambda: 0.5,
                                 get_explicit_target=lambda: 2)
    expect(grab_fsm.tick(observation(1)) == PatrolPhase.VERIFY,
           "绳类边未进入 VERIFY")
    expect(grab_fsm.tick(observation(2)) == PatrolPhase.POSITIONING,
           "JUMP_GRAB 仍按 grab_y 判 y（BUG-11 回归：VERIFY 通过应链式进 ARRIVED→POSITIONING）")

    # #37：landing_seen 但 pid 仍停在源台 → VERIFY 延窗（不立刻判失败触发安全位）。
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, evidence={"landing_seen": True, "dx": 50.0, "dy": 0.0})
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))                        # VERIFY
    clock.sleep(0.31)
    expect(fsm.tick(observation(1)) == PatrolPhase.VERIFY,
           "#37：landing_seen 但 pid 未刷新到目标台时不应 0.3s 就判失败")
    expect(fsm.tick(observation(2)) == PatrolPhase.POSITIONING,
           "#37：延窗内 pid 刷新到目标台应 VERIFY 通过并链式进 POSITIONING")
    # pid 超过延窗仍停在源台 → 仍要失败恢复
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, evidence={"landing_seen": True, "dx": 50.0, "dy": 0.0})
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))
    clock.sleep(0.31)
    fsm.tick(observation(1))
    clock.sleep(VERIFY_LANDING_EXTEND_S + 0.01)
    expect(fsm.tick(observation(1)) == PatrolPhase.RECOVER,
           "#37：延窗过后 pid 仍是源台应失败恢复")

    # #37：安全位——角色已在目标台（x 在目标台、不在源台）时不做微动作/拉回源台。
    clock = _FakeClock()
    motion = PatrolMotion(ok=False)
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))
    clock.sleep(0.31)
    expect(fsm.tick(observation(1)) == PatrolPhase.RECOVER, "#37 前置：应进 RECOVER")
    on_target = {"platform_id": 1, "world_pos": (100.0, 55.0)}
    expect(fsm.tick(on_target) == PatrolPhase.OBSERVE
           and motion.micro_calls == 0 and not motion.walk_targets,
           "#37：已在目标台时不应做源台微动作/安全位拉回")

    # #45 勾选平台巡路：只把勾选平台当目标（路径可路过未勾选平台），勾选全到过算一圈。
    nodes3 = {
        1: SimpleNamespace(x_min=-50.0, x_max=50.0, y=100.0),
        2: SimpleNamespace(x_min=20.0, x_max=120.0, y=100.0),
        3: SimpleNamespace(x_min=150.0, x_max=250.0, y=100.0),
    }
    e12 = PlatformEdge(1, 2, "WALK_RIGHT", 1.0, takeoff_x=0.0,
                       takeoff_y=100.0, landing_x=50.0, target_y=100.0)
    e23 = PlatformEdge(2, 3, "WALK_RIGHT", 1.0, takeoff_x=70.0,
                       takeoff_y=100.0, landing_x=200.0, target_y=100.0)
    paths3 = {(1, 2): [e12], (2, 3): [e23], (1, 3): [e12, e23],
              (2, 1): [e12], (3, 2): [e23], (3, 1): [e23, e12]}
    graph3 = SimpleNamespace(
        nodes=nodes3,
        find_path=lambda a, b, edge_penalty_fn=None:
        list(paths3.get((int(a), int(b)), [])))

    clock = _FakeClock()
    logs = []
    picked = {1, 3}
    motion = PatrolMotion(evidence={"landing_seen": True, "dx": 50.0, "dy": 0.0})
    fsm = PlatformPatrolFSM(graph3, motion, log=logs.append, clock=clock.clock,
                            dwell_sampler=lambda: 0.0,
                            get_target_pids=lambda: picked)
    fsm._observe(observation(1))
    fsm._plan()
    expect(fsm.target_pid == 3,
           "#45：勾选 {1,3} 时应跳过未勾选的 P2，实际 target=%r" % (fsm.target_pid,))
    fsm.visited.update({1, 3})
    fsm.target_pid = None
    logs.clear()
    fsm._plan()
    expect(fsm.target_pid == 3 and any("勾选平台遍历完成" in l for l in logs),
           "#45：勾选平台全到过后应清空重巡并记录「勾选平台遍历完成」")

    logs.clear()
    fsm_stay = PlatformPatrolFSM(graph3, motion, log=logs.append,
                                 clock=_FakeClock().clock, dwell_sampler=lambda: 0.0,
                                 get_target_pids=lambda: {1})
    fsm_stay._observe(observation(1))
    fsm_stay.visited.add(1)
    fsm_stay._plan()
    expect(fsm_stay.phase == PatrolPhase.DWELLING
           and any("原地驻留" in l for l in logs),
           "#45：只勾当前台时应在原地驻留，而不是进恢复")

    bad_graph = SimpleNamespace(
        nodes=nodes3,
        find_path=lambda a, b, edge_penalty_fn=None:
        ([e12] if (int(a), int(b)) == (1, 2) else []))
    logs.clear()
    fsm_bad = PlatformPatrolFSM(bad_graph, motion, log=logs.append,
                                clock=_FakeClock().clock, dwell_sampler=lambda: 0.0,
                                get_target_pids=lambda: {3})
    fsm_bad._observe(observation(1))
    fsm_bad._plan()
    expect(fsm_bad.target_pid == 2 and any("勾选平台均不可达" in l for l in logs),
           "#45：勾选平台不可达时应告警并临时退回全图（选 P2）")

    fsm_all = PlatformPatrolFSM(graph3, motion, clock=_FakeClock().clock,
                                dwell_sampler=lambda: 0.0, get_target_pids=lambda: [],
                                target_rng=lambda lo, hi: lo)   # #18：固定取最优候选，保持断言确定
    fsm_all._observe(observation(1))
    fsm_all.visited.add(1)
    fsm_all._plan()
    expect(fsm_all.target_pid == 2,
           "#45：未勾选（空列表）应保持全图巡路（选 P2），实际 %r" % (fsm_all.target_pid,))

    # #18：前 3 名按 3/2/1 权重加权随机——注入 target_rng 验证分档选择。
    # 候选 P2(1 边) 排第一权重 3、P3(2 边) 排第二权重 2，总权重 5。
    def _ranked_pick(u):
        fsm_r = PlatformPatrolFSM(graph3, PatrolMotion(), clock=_FakeClock().clock,
                                  target_rng=lambda lo, hi: u)
        fsm_r._observe(observation(1))
        return fsm_r._best_target(1, [2, 3])

    _p_lo = _ranked_pick(0.0)
    _p_hi = _ranked_pick(4.9)
    _p_mid = _ranked_pick(3.5)
    expect(_p_lo and _p_lo[1] == 2 and _p_hi and _p_hi[1] == 3
           and _p_mid and _p_mid[1] == 3,
           "#18 前 3 名加权随机：u≤3 应选第一候选 P2、u>3 应落到第二候选 P3")

    print("[self-test] PlatformPatrolFSM 33 组断言全绿：八阶段/五步观测/"
          "0.3s VERIFY/目标Y/绳类 y 口径/动作证据/三级恢复/安全位/掉层即算/攻击中断/驻留0直接遍历/"
          "换边归零/三级不减 visited 无下层边跳过强制下跳/29a V5 贴面/29b 中断冷却/31a 未知等待/"
          "37 VERIFY 延窗+目标台不拉回/45 勾选平台巡路/"
          "驻留点A+B（到达偏置/前瞻/不折返/去重换位/危险区避让/窄台兜底/原地驻留概率/白名单单台不前瞻）/"
          "中断观察停顿+战斗结束观察（防抽搐式折返）")


if __name__ == "__main__":
    _selftest()
    _patrol_selftest()
