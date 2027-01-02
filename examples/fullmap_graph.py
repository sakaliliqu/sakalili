"""全图巡路 · 拓扑图构建与路径规划（对应设计文档 04）。

流程：
  1. PlatformGraphBuilder：把原始 footholds 链式串联、同层合并成 PlatformNode，
     保留 raw_lines 供 surface_y_at() 对斜坡做局部插值（严禁平均化成水平线）。
  2. 动作边自动生成：
       DOWN_JUMP                 下跳（重叠区间 + 高差窗口 + 射线遮挡截断）
       JUMP_LEFT/RIGHT           raw foothold 抛物线跳（含下降支截获与 confidence）
       WALK_*_DROP               自然下落（g=2000、终端速度 670）
       JUMP_*_LONG_DROP          深层遮挡后的长落差跳
       CLIMB_UP/DOWN             梯绳（上下端与平台相交）
       JUMP_GRAB                 抛物线跳抓悬空梯绳
       JUMP_ROPE_LEFT/RIGHT      双绳高度窗联合侧跳
       PORTAL                    同图 pt/type=2 成对传送
  3. PlatformGraph.find_path：字典序 metric=(cost,rope_count,hop_count)。

坐标系：游戏 foothold 的 Y 轴向下为正，原点约在地图中心，X/Y 均可为负。
所有高差/距离均按带符号代数运算（文档 §8.1）。

离线自测：
    python fullmap_graph.py [map_json]
默认读 E:\\w11\\XUEXI\\mxdjson\\data\\maps\\30000.json，
打印平台节点、边统计，并用给定世界坐标规划若干路径。
"""
from __future__ import annotations

import heapq
import json
import math
import os
import sys
import tempfile
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple

# ---- 动作类型 ----
ACT_DOWN_JUMP = "DOWN_JUMP"
ACT_JUMP_LEFT = "JUMP_LEFT"
ACT_JUMP_RIGHT = "JUMP_RIGHT"
ACT_JUMP_UP = "JUMP_UP"
ACT_CLIMB_UP = "CLIMB_UP"
ACT_CLIMB_DOWN = "CLIMB_DOWN"
ACT_WALK_LEFT = "WALK_LEFT"
ACT_WALK_RIGHT = "WALK_RIGHT"
ACT_WALK_LEFT_DROP = "WALK_LEFT_DROP"
ACT_WALK_RIGHT_DROP = "WALK_RIGHT_DROP"
ACT_JUMP_LEFT_LONG_DROP = "JUMP_LEFT_LONG_DROP"
ACT_JUMP_RIGHT_LONG_DROP = "JUMP_RIGHT_LONG_DROP"
ACT_PORTAL = "PORTAL"
ACT_JUMP_GRAB = "JUMP_GRAB"
ACT_ROPE_JUMP_LEFT = "JUMP_ROPE_LEFT"
ACT_ROPE_JUMP_RIGHT = "JUMP_ROPE_RIGHT"

# ---- 物理参数（可按地图/职业微调）----
MAX_RUN_JUMP_DX = 280      # 助跑起跳最大水平距离
MAX_JUMP_UP_DY = 77        # 小跳最大上跳高度：|v_y0|²/(2g)=555²/4000（文档 04 §4.2）
MAX_JUMP_DOWN_DY = 120     # 普通侧跳允许的下沉
DOWN_JUMP_MIN_DY = 35      # 下跳最小高差（文档 04 §4.1）
WALK_DROP_MIN_DY = 12      # 自然走落最小高差（小落差桥/台阶可直接走下，不必凑满下跳 35px）
DOWN_JUMP_MAX_DY = 320     # 下跳最大高差
DOWN_JUMP_MIN_OVERLAP = 50 # 下跳原始重叠区最小宽度
MERGE_DY = 12              # 同层合并高度容差
MERGE_GAP = 20             # 同层合并水平缝隙容差
# 按地图显式合并的平台对：地图 JSON 的 foothold 缺口大于 MERGE_GAP 时，同一物理平台
# 会被 _merge_chains 拆成多段。键=map_id，值=按 raw 构建出的平台 id 对（用户真机确认）。
# 只在合并后重新编号，再绑梯绳/建边；不影响其它地图。
PLATFORM_MERGE_PAIRS = {
    "40001": [(1, 2), (4, 5), (7, 8), (12, 13), (14, 15), (16, 17)],
    # 104030001 两条连续斜坡：左 P10+P12 (-720,995)→(-630,1055)→(-540,1115)、
    # 右 P13+P11 (810,1115)→(900,1055)→(990,995)，端点重合、斜率一致 → 各并成一条。
    "104030001": [(10, 12), (11, 13)],
}
TAKEOFF_NEAR = 10          # 起跳门控：距 raw foothold 边缘内侧近端
TAKEOFF_FAR = 35           # 起跳门控：距 raw foothold 边缘内侧远端
SAFE_MARGIN = 10           # 下跳重叠区两端安全边距
MOVE_SPEED_PX_S = 125.0    # 标准移速，用于 A* 启发归一化
# ---- 梯绳绑定容差（文档 04 §4.3）----
LADDER_BOTTOM_DY_MIN = -5  # 底端允许高于平台表面最多 5px（超过 5px 视为悬空，改走 JUMP_GRAB）
LADDER_BOTTOM_DY_MAX = 35  # 底端允许低于/插入平台表面最多 35px
LADDER_BOTTOM_DY = 35      # 兼容保留：旧对称常量别名
LADDER_TOP_DY_MIN = -20    # 顶端与平台表面高差下限（允许高出平台 20px）
LADDER_TOP_DY_MAX = 40     # 顶端与平台表面高差上限（允许低于平台 40px）
# ---- 跳跃运动学（文档 04 §4.2）----
JUMP_VY0 = -555.0          # 起跳垂直初速度（px/s）
JUMP_G = 2000.0            # 重力（px/s²）
JUMP_VX = 125.0            # 空中水平推进基准（px/s）
JUMP_A_PUSH = 1800.0       # 方案-1：水平起步加速度（px/s²），约 0.07s 到满速
JUMP_V_MAX = 125.0         # 方案-1：水平最大速度（px/s），用于反解抓绳时刻
JUMP_MAX_AIR_S = 0.5       # 空中水平推进最多按 0.5s 计
JUMP_GRAB_MAX_AIR_S = 0.55  # 方案-1：抓绳允许到 2·apex（落地不可抓），仅用于跳抓边
JUMP_GRAB_DX_MIN = 16.0     # 观察-9：起跳点离绳太近（<16px）横向容错消失，直接不建边
JUMP_GRAB_DX_PREF = (24.0, 64.0)   # 健康距离带：优先在这里选起跳点
LAND_SAFE = 8              # 目标落点安全边距（px）
# 2026-12-17 #37：上升侧跳「过沿高度」约束。普通侧跳模型不含起跳延迟，实测按跳→垂直
# 离地有约 0.08s 起步延迟（期间水平照走）；距目标近沿太近的上升跳过沿时高度不足会撞墙
# （40002 P12→P10 起跳 659 距近沿仅 22px，0/14 败；30px 以上才稳）。
SIDE_JUMP_TAKEOFF_DELAY_S = 0.08   # 过沿高度评估时的垂直起步延迟（s）
SIDE_JUMP_CLEAR_MARGIN = 8.0       # 过目标近沿时至少保留的高度裕量（px）
TERMINAL_FALL_SPEED = 670.0
# 动作耗时基准（秒，按实机动作周期标定，用于耗时加权位置感知 Dijkstra）：
PORTAL_COST = 0.80           # 走近传送门 + 按上 + 过图/换位
DOWN_JUMP_BASE_COST = 0.75   # 按住下(0.14s)+点跳(0.08s)+落稳(0.53s)，叠加自由落体时间
JUMP_UP_BASE_COST = 0.85     # 原地上跳动作与落稳基线，叠加高度微调
WALK_DROP_BASE_COST = 0.45   # 走出平台边缘自然下落基线，叠加自由落体时间
JUMP_GRAB_BASE_COST = 1.60   # 跳抓：助跑/对位 + 抓绳吸附 + 风险惩罚（另叠加抓点到绳顶爬绳耗时）
ROPE_JUMP_BASE_COST = 1.50   # 双绳侧跳：换向/起跳/抓稳基线（另叠加源绳下爬与目标绳上爬耗时）
LONG_DROP_BASE_COST = 0.65   # 深层抛物线长落差跳基线，叠加下落时间
CLIMB_UP_BASE_COST = 1.60    # 爬梯/绳上行基线（对准绳心 + 入梯 + 爬顶出梯）
CLIMB_DOWN_BASE_COST = 1.60  # 爬梯/绳下行基线（对准 + 趴地试探 + 下落着地）
# 04 §3.2：同图传送只在「门口对门口」的短距离内才合并成捷径；
# 距离过远的同图门（走到另一个门口）不该被当成瞬移捷径，默认 150px。
TELEPORT_DISTANCE_PX = 150.0


def normalize_map_id(map_id) -> str:
    """归一化地图 ID（去除纯数字前导零，如 '000040001' -> '40001'）。"""
    s = "" if map_id is None else str(map_id).strip()
    if s.isdigit():
        return str(int(s))
    return s


def _as_bool(val) -> bool:
    """严格解析地图 JSON 中的布尔/数字/字符串标记，避免 '0'/'false' 被 bool() 误判为 True。"""
    if isinstance(val, bool):
        return val
    if val is None:
        return False
    if isinstance(val, (int, float)):
        return bool(val) and math.isfinite(float(val))
    if isinstance(val, str):
        return val.strip().lower() not in ("", "0", "false", "no", "off", "none", "null")
    return bool(val)


def _same_map_id(a, b) -> bool:
    """按归一化口径比较两个 map_id（兼容 '000040001' 与 '40001'），拒绝 None/空串误匹配。"""
    if a is None or b is None:
        return False
    sa, sb = str(a).strip(), str(b).strip()
    if not sa or not sb:
        return False
    return sa == sb or normalize_map_id(sa) == normalize_map_id(sb)


def map_id_filename_candidates(map_id) -> List[str]:
    """同时兼容旧格式 '<id>.json' 与 sakaliliqu/map 的 9 位零填充 '<id:09d>.json'。"""
    s = "" if map_id is None else str(map_id).strip()
    if not s:
        return []
    out: List[str] = [f"{s}.json"]
    if s.isdigit():
        n = int(s)
        for cand in (f"{n:09d}.json", f"{n}.json"):
            if cand not in out:
                out.append(cand)
    return out


def resolve_map_json_path(map_id, explicit_path: str = "",
                          search_dirs: Optional[List[str]] = None) -> Optional[str]:
    """按优先级定位地图 JSON 文件，兼容显式文件、显式目录及 9 位/无前导零命名。"""
    exp = str(explicit_path or "").strip()
    dirs: List[str] = []
    if exp:
        if os.path.isfile(exp):
            return exp
        if os.path.isdir(exp):
            dirs.append(exp)
    for d in (search_dirs or ()):
        if d:
            dirs.append(str(d))
    cands = map_id_filename_candidates(map_id)
    if not cands:
        return None
    for d in dirs:
        for fn in cands:
            p = os.path.join(d, fn)
            if os.path.isfile(p):
                return p
    return None



def jump_air_time(src_y: float, dst_y: float) -> Optional[float]:
    """下降支到达目标高度的时刻；抛物线达不到时返回 None。"""
    dy = float(dst_y) - float(src_y)
    disc = JUMP_VY0 * JUMP_VY0 + 2.0 * JUMP_G * dy
    if disc < 0:
        return None
    return (-JUMP_VY0 + math.sqrt(disc)) / JUMP_G


def jump_travel(src_y: float, dst_y: float) -> Optional[float]:
    """按 04 §4.2 求跳跃能推进的水平距离；达不到目标高度返回 None。"""
    air = jump_air_time(src_y, dst_y)
    if air is None:
        return None
    return JUMP_VX * min(JUMP_MAX_AIR_S, air)


def natural_fall_time(drop_y: float, gravity: float = JUMP_G,
                      terminal: float = TERMINAL_FALL_SPEED) -> float:
    """文档 04 §4.4：先加速到终端速度，再按终端速度匀速下落。"""
    drop_y = max(0.0, float(drop_y))
    terminal_t = terminal / gravity
    terminal_y = 0.5 * gravity * terminal_t ** 2
    if drop_y <= terminal_y:
        return math.sqrt(2.0 * drop_y / gravity)
    return terminal_t + (drop_y - terminal_y) / terminal


def jump_y_at(takeoff_y: float, air_time: float) -> float:
    return float(takeoff_y) + JUMP_VY0 * air_time + 0.5 * JUMP_G * air_time ** 2


def jump_x_at(air_time: float) -> float:
    """方案-1：水平位移分段模型 x(t)=½·a·t²(t≤t_acc)，之后 v_max·t−v_max²/(2a)。"""
    t = max(0.0, float(air_time))
    t_acc = JUMP_V_MAX / JUMP_A_PUSH
    if t <= t_acc:
        return 0.5 * JUMP_A_PUSH * t * t
    return JUMP_V_MAX * t - JUMP_V_MAX * JUMP_V_MAX / (2.0 * JUMP_A_PUSH)


def jump_time_for(dx: float) -> float:
    """方案-1：解 x(t)=|dx| 求抓绳时刻（分段模型的解析逆，替代 Δx/匀速）。"""
    dx = abs(float(dx))
    t_acc = JUMP_V_MAX / JUMP_A_PUSH
    d_acc = 0.5 * JUMP_A_PUSH * t_acc * t_acc
    if dx <= d_acc:
        return (2.0 * dx / JUMP_A_PUSH) ** 0.5
    return (dx + JUMP_V_MAX * JUMP_V_MAX / (2.0 * JUMP_A_PUSH)) / JUMP_V_MAX


def _gate_samples(lo: float, hi: float, step: float = 5.0) -> List[float]:
    """在起跳门控区间内采样候选起跳点，并始终包含远端。"""
    if hi < lo - 1e-6:
        return []
    out, x = [], float(lo)
    while x <= float(hi) + 1e-6:
        out.append(x)
        x += step
    if not out or abs(out[-1] - hi) > 1e-6:
        out.append(float(hi))
    return out


@dataclass
class PlatformNode:
    """宏观平台节点（多条同层 foothold 合并后的可站立面）。"""
    id: int
    x_min: int
    x_max: int
    y: int
    length: int = 0
    layer: int = 0
    foothold_ids: List[int] = field(default_factory=list)
    raw_lines: List[dict] = field(default_factory=list)
    forbid_fall_down: bool = False
    spawn_count: int = 0
    spawn_x_range: Optional[Tuple[float, float]] = None
    respawn_s: float = 0.0
    spawn_points: List[Tuple[float, float]] = field(default_factory=list)

    def __post_init__(self):
        if not self.length:
            self.length = self.x_max - self.x_min

    def surface_y_at(self, x: float) -> float:
        """平台在指定 X 处的精确表面高度（斜坡/台阶局部插值）。"""
        cand: List[float] = []
        nearest_dx: Optional[float] = None
        nearest_y: Optional[float] = None
        for ln in self.raw_lines:
            x1, y1 = float(ln["x1"]), float(ln["y1"])
            x2, y2 = float(ln["x2"]), float(ln["y2"])
            dx = x2 - x1
            if abs(dx) < 1e-9:
                continue
            if min(x1, x2) <= x <= max(x1, x2):
                cand.append(y1 + (x - x1) / dx * (y2 - y1))
            else:
                for ex, ey in ((x1, y1), (x2, y2)):
                    ed = abs(x - ex)
                    if nearest_dx is None or ed < nearest_dx:
                        nearest_dx = ed
                        nearest_y = ey
        if cand:
            return min(cand, key=lambda v: abs(v - self.y))
        if nearest_y is not None:
            return float(nearest_y)
        return float(self.y)

    def forbids_fall_down_at(self, x: float) -> bool:
        """指定 X 处所在原始 foothold 是否标记了 forbidFallDown（不可下跳）。"""
        if self.forbid_fall_down:
            return True
        matched = False
        for ln in self.raw_lines:
            x1, x2 = float(ln["x1"]), float(ln["x2"])
            if min(x1, x2) - 1e-6 <= x <= max(x1, x2) + 1e-6:
                matched = True
                if _as_bool(ln.get("forbidFallDown")):
                    return True
        return False if matched else self.forbid_fall_down

    def contains_x(self, x: float, pad: float = 0.0) -> bool:
        return self.x_min - pad <= x <= self.x_max + pad


@dataclass
class LadderRopeNode:
    """梯子 / 绳索（跨层垂直通道）。y1=顶端（小），y2=底端（大）。"""
    id: int
    x: int
    y1: int
    y2: int
    is_ladder: bool = False
    bottom_platform_id: Optional[int] = None
    top_platform_id: Optional[int] = None

    @property
    def length(self) -> int:
        return abs(self.y2 - self.y1)


@dataclass
class PlatformEdge:
    """平台间有向动作边。"""
    from_id: int
    to_id: int
    action: str
    cost: float
    trigger_x: Optional[float] = None
    trigger_x_range: Optional[Tuple[float, float]] = None
    landing_x: Optional[float] = None
    target_y: Optional[float] = None
    ladder_id: Optional[int] = None
    is_rope: bool = False
    description: str = ""
    takeoff_x: Optional[float] = None
    takeoff_x_range: Optional[Tuple[float, float]] = None
    takeoff_y: Optional[float] = None
    landing_x_range: Optional[Tuple[float, float]] = None
    target_ladder_id: Optional[int] = None
    confidence: Optional[float] = None
    portal_name: Optional[str] = None
    target_portal_name: Optional[str] = None
    rope_y_top: Optional[float] = None      # 方案-1：绳的竖直界（y1/y2），用于 y(t*) 校验
    rope_y_bot: Optional[float] = None
    grab_t: Optional[float] = None          # 方案-1：分段加速反解的抓绳时刻
    # 视频 f76「有效起跳窗」语义：窗内任一点都能命中抓绳高度窗。建图时把全体
    # 候选 (launch_x, confidence) 一并带出来，运行时按角色实位/走位方向挑点，
    # 避免固定单点逼出反向走位、带着反向速度离地（2026-12-16 实测）。
    takeoff_candidates: Optional[List[Tuple[float, float]]] = None


class PlatformGraph:
    """平台拓扑图 + 耗时加权位置感知寻路。"""

    def __init__(self, map_id: str, nodes: Dict[int, PlatformNode],
                 ladders: List[LadderRopeNode], edges: List[PlatformEdge],
                 portals: Optional[List[dict]] = None,
                 has_life_data: bool = False,
                 mob_rate: float = 1.0):
        self.map_id = map_id
        self.nodes = nodes
        self.ladders = ladders
        self.edges = edges
        self.portals = list(portals or [])
        self.has_life_data = bool(has_life_data)
        self.mob_rate = float(mob_rate) if mob_rate else 1.0
        self._out: Dict[int, List[PlatformEdge]] = defaultdict(list)
        for e in edges:
            self._out[e.from_id].append(e)

    def get_outgoing_edges(self, pid: int) -> List[PlatformEdge]:
        return self._out.get(pid, [])

    def node_at(self, wx: float, wy: float,
                y_tol: float = 60.0) -> Optional[PlatformNode]:
        """世界坐标 → 所在平台（x 覆盖优先，取 y 最近）。"""
        best, best_d = None, None
        for nd in self.nodes.values():
            if not nd.contains_x(wx, pad=6):
                continue
            d = abs(nd.surface_y_at(wx) - wy)
            if best_d is None or d < best_d:
                best, best_d = nd, d
        if best is None or best_d > y_tol:
            return None
        return best

    def _heuristic(self, a: int, b: int) -> float:
        na, nb = self.nodes.get(a), self.nodes.get(b)
        if not na or not nb:
            return 0.0
        ax = (na.x_min + na.x_max) / 2.0
        bx = (nb.x_min + nb.x_max) / 2.0
        return math.hypot(bx - ax, nb.y - na.y) / MOVE_SPEED_PX_S

    def _edge_entry_exit_x(
        self, e: PlatformEdge, cur_x: Optional[float]
    ) -> Tuple[Optional[float], Optional[float]]:
        """计算在当前位置 cur_x 执行动作边 e 时的 (入口 x, 出口落点 x)。

        对 DOWN_JUMP / JUMP_UP：角色可在 trigger_x_range 任意点直接触发，
        入口即 clamp(cur_x, lo, hi)，免去无意义的先走到平台中心再跳。
        对 JUMP_GRAB：从 takeoff_candidates / takeoff_x_range 中选离 cur_x 最近的合法起跳点。
        """
        act = e.action
        if act in (ACT_DOWN_JUMP, ACT_JUMP_UP) and e.trigger_x_range is not None:
            lo = float(e.trigger_x_range[0])
            hi = float(e.trigger_x_range[1])
            if lo > hi:
                lo, hi = hi, lo
            if cur_x is not None:
                ex = min(hi, max(lo, float(cur_x)))
            elif e.trigger_x is not None:
                ex = float(e.trigger_x)
            else:
                ex = 0.5 * (lo + hi)
            return ex, ex
        if act == ACT_JUMP_GRAB:
            entry: Optional[float] = None
            if cur_x is not None:
                if e.takeoff_candidates:
                    entry = min(
                        (float(c[0]) for c in e.takeoff_candidates),
                        key=lambda x: abs(x - float(cur_x)),
                    )
                elif e.takeoff_x_range is not None:
                    lo = float(e.takeoff_x_range[0])
                    hi = float(e.takeoff_x_range[1])
                    if lo > hi:
                        lo, hi = hi, lo
                    entry = min(hi, max(lo, float(cur_x)))
            if entry is None:
                if e.takeoff_x is not None:
                    entry = float(e.takeoff_x)
                elif e.takeoff_x_range is not None:
                    entry = 0.5 * (float(e.takeoff_x_range[0]) + float(e.takeoff_x_range[1]))
                elif e.trigger_x is not None:
                    entry = float(e.trigger_x)
            exit_x = (float(e.landing_x) if e.landing_x is not None
                      else (float(e.trigger_x) if e.trigger_x is not None else entry))
            return entry, exit_x
        entry = (float(e.takeoff_x) if e.takeoff_x is not None
                 else (float(e.trigger_x) if e.trigger_x is not None else None))
        exit_x = (float(e.landing_x) if e.landing_x is not None
                  else (float(e.trigger_x) if e.trigger_x is not None else entry))
        if exit_x is None:
            dst = self.nodes.get(e.to_id)
            if dst is not None:
                exit_x = 0.5 * (float(dst.x_min) + float(dst.x_max))
        return entry, exit_x

    def shortest_paths_from(
        self,
        start_pid: int,
        start_x: Optional[float] = None,
        edge_penalty_fn=None,
        walk_speed: float = MOVE_SPEED_PX_S,
        x_bucket_px: float = 32.0,
    ) -> Dict[int, Tuple[float, Optional[float], List[PlatformEdge]]]:
        """耗时加权位置感知单源 Dijkstra：一次算出当前位置到全图各平台的最优耗时与路径。

        状态为 (pid, round(x / x_bucket_px))，每条边叠加平台内水平走位耗时
        |entry_x - cur_x| / walk_speed + e.cost + penalty。
        返回 {pid: (total_sec, end_x, path_edges)}。
        """
        if start_pid not in self.nodes:
            return {}
        spd = float(walk_speed) if walk_speed and float(walk_speed) > 0 else MOVE_SPEED_PX_S
        bkt = max(1.0, float(x_bucket_px))
        sx: Optional[float] = None
        if start_x is not None:
            try:
                _val = float(start_x)
                if math.isfinite(_val):
                    sx = _val
            except (TypeError, ValueError):
                sx = None

        def _metric(cost: float, ropes: int, hops: int) -> Tuple[int, int, int]:
            return (int(round(cost * 100)), ropes, hops)

        def _state_key(pid: int, x: Optional[float]) -> Tuple[int, Optional[int]]:
            if x is None or not math.isfinite(x):
                return (pid, None)
            return (pid, int(round(x / bkt)))

        start_m = _metric(0.0, 0, 0)
        start_k = _state_key(start_pid, sx)
        open_set = [(start_m, 0, 0.0, start_pid, sx, [])]
        best_state: Dict[Tuple[int, Optional[int]], Tuple[int, int, int]] = {start_k: start_m}
        results: Dict[int, Tuple[float, Optional[float], List[PlatformEdge]]] = {}
        sequence = 0

        while open_set:
            cur_m, _seq, cost, pid, cur_x, path = heapq.heappop(open_set)
            sk = _state_key(pid, cur_x)
            if cur_m != best_state.get(sk):
                continue
            if pid not in results:
                results[pid] = (cost, cur_x, path)
            ropes = cur_m[1]
            hops = cur_m[2]
            for e in self.get_outgoing_edges(pid):
                if e.to_id not in self.nodes:
                    continue
                pen = 0.0
                if edge_penalty_fn is not None:
                    pen = float(edge_penalty_fn(e) or 0.0)
                    if not math.isfinite(pen):
                        continue
                    if pen < 0.0:
                        pen = 0.0
                entry_x, exit_x = self._edge_entry_exit_x(e, cur_x)
                if entry_x is not None and not math.isfinite(entry_x):
                    entry_x = None
                if exit_x is not None and not math.isfinite(exit_x):
                    exit_x = None
                walk_t = (abs(entry_x - cur_x) / spd
                          if (cur_x is not None and entry_x is not None) else 0.0)
                nc = cost + walk_t + e.cost + pen
                if not math.isfinite(nc):
                    continue
                nr = ropes + (1 if e.ladder_id is not None else 0)
                nh = hops + 1
                nm = _metric(nc, nr, nh)
                nk = _state_key(e.to_id, exit_x)
                if nk in best_state and nm >= best_state[nk]:
                    continue
                best_state[nk] = nm
                sequence += 1
                heapq.heappush(open_set, (nm, sequence, nc, e.to_id, exit_x, path + [e]))
        return results

    def find_path(self, start_pid: int, target_pid: int,
                  edge_penalty_fn=None,
                  start_x: Optional[float] = None) -> Optional[List[PlatformEdge]]:
        """按字典序 metric=(round(total_cost*100), rope_count, hop_count) 返回最优动作边序列。

        当传入 start_x 时启用位置感知耗时（叠加平台内水平走位秒数）；
        start_x 为 None 时保持原纯边权字典序 Dijkstra（兼容离线静态路径与历史单测）。
        """
        if start_pid not in self.nodes or target_pid not in self.nodes:
            return None
        if start_pid == target_pid:
            return []
        if start_x is not None:
            res = self.shortest_paths_from(
                start_pid, start_x=start_x, edge_penalty_fn=edge_penalty_fn)
            hit = res.get(target_pid)
            return list(hit[2]) if hit is not None else None

        def metric(cost: float, ropes: int, hops: int) -> Tuple[int, int, int]:
            return (int(round(cost * 100)), ropes, hops)

        start_metric = metric(0.0, 0, 0)
        # (metric, sequence, raw_cost, pid, path)
        open_set = [(start_metric, 0, 0.0, start_pid, [])]
        best: Dict[int, Tuple[int, int, int]] = {start_pid: start_metric}
        sequence = 0
        while open_set:
            current_metric, _seq, cost, pid, path = heapq.heappop(open_set)
            if current_metric != best.get(pid):
                continue
            if pid == target_pid:
                return path
            ropes = current_metric[1]
            hops = current_metric[2]
            for e in self.get_outgoing_edges(pid):
                pen = 0.0
                if edge_penalty_fn is not None:
                    pen = float(edge_penalty_fn(e) or 0.0)
                    if not math.isfinite(pen):
                        continue
                    if pen < 0.0:
                        pen = 0.0
                nc = cost + e.cost + pen
                if not math.isfinite(nc):
                    continue
                nr = ropes + (1 if e.ladder_id is not None else 0)
                nh = hops + 1
                nm = metric(nc, nr, nh)
                if e.to_id in best and nm >= best[e.to_id]:
                    continue
                best[e.to_id] = nm
                sequence += 1
                heapq.heappush(open_set, (nm, sequence, nc, e.to_id, path + [e]))
        return None

    def build_tsp_patrol_order(
        self,
        platform_ids,
        start_pid: Optional[int] = None,
        edge_penalty_fn=None,
    ) -> List[int]:
        """对给定平台集合按真实秒数耗时求近优巡逻环（最近邻 + 2-opt 局部改进）。"""
        pids: List[int] = []
        for p in platform_ids or ():
            try:
                pi = int(p)
            except (TypeError, ValueError):
                continue
            if pi in self.nodes and pi not in pids:
                pids.append(pi)
        start_id: Optional[int] = None
        if start_pid is not None:
            try:
                cand = int(start_pid)
                if cand in pids:
                    start_id = cand
            except (TypeError, ValueError):
                start_id = None
        if len(pids) <= 2:
            if len(pids) == 2 and start_id is not None and pids[0] != start_id:
                return [pids[1], pids[0]]
            return pids
        # 预计算全对真实耗时矩阵（以各平台中心为代表起点）
        INF = 1e9
        dist: Dict[Tuple[int, int], float] = {}
        for u in pids:
            nd = self.nodes[u]
            cx = 0.5 * (float(nd.x_min) + float(nd.x_max))
            sp = self.shortest_paths_from(u, start_x=cx, edge_penalty_fn=edge_penalty_fn)
            for v in pids:
                if u == v:
                    dist[(u, v)] = 0.0
                elif v in sp:
                    dist[(u, v)] = sp[v][0]
                else:
                    dist[(u, v)] = INF

        def _tour_cost(order: List[int]) -> float:
            n = len(order)
            return sum(dist[(order[i], order[(i + 1) % n])] for i in range(n))

        def _nn_from(seed: int) -> List[int]:
            rem = [p for p in pids if p != seed]
            tour = [seed]
            while rem:
                cur = tour[-1]
                nxt = min(rem, key=lambda x: (dist[(cur, x)], x))
                tour.append(nxt)
                rem.remove(nxt)
            return tour

        if start_id is not None:
            best_order = _nn_from(start_id)
        else:
            best_order = min((_nn_from(s) for s in pids), key=_tour_cost)

        # 有向 2-opt（及单点重插）优化，避免有向图反转坏边
        best_cost = _tour_cost(best_order)
        n = len(best_order)
        improved = True
        iters = 0
        while improved and iters < 32:
            improved = False
            iters += 1
            for i in range(1, n - 1):
                for j in range(i + 1, n):
                    cand = best_order[:i] + list(reversed(best_order[i:j + 1])) + best_order[j + 1:]
                    c = _tour_cost(cand)
                    if c + 1e-6 < best_cost:
                        best_order, best_cost = cand, c
                        improved = True
            for i in range(1, n):
                node = best_order[i]
                base = best_order[:i] + best_order[i + 1:]
                for j in range(1, n):
                    if j == i:
                        continue
                    cand = base[:j] + [node] + base[j:]
                    c = _tour_cost(cand)
                    if c + 1e-6 < best_cost:
                        best_order, best_cost = cand, c
                        improved = True
                        break
        return best_order

    def filter_subgraph(self, allowed_platforms=None,
                        allowed_ladders=None) -> "PlatformGraph":
        """按勾选平台/绳梯构建受限子图（只保留勾选节点、绳梯与内部边）。

        allowed_platforms 为空/None 表示不限制平台（全图平台）；
        allowed_ladders   为空/None 表示不限制绳梯（全图绳梯）。
        """
        p_set = set()
        for pid in (allowed_platforms or ()):
            try:
                p_set.add(int(pid))
            except (TypeError, ValueError):
                continue
        l_set = set()
        for lid in (allowed_ladders or ()):
            try:
                l_set.add(int(lid))
            except (TypeError, ValueError):
                continue
        if not p_set and not l_set:
            return self
        keep_p = p_set if p_set else set(self.nodes.keys())
        new_nodes = {pid: nd for pid, nd in self.nodes.items() if pid in keep_p}
        if l_set:
            new_ladders = [ld for ld in self.ladders if int(ld.id) in l_set]
        else:
            new_ladders = list(self.ladders)
        new_edges: List[PlatformEdge] = []
        for e in self.edges:
            if int(e.from_id) not in keep_p or int(e.to_id) not in keep_p:
                continue
            if l_set:
                if e.ladder_id is not None and int(e.ladder_id) not in l_set:
                    continue
                if (e.target_ladder_id is not None
                        and int(e.target_ladder_id) not in l_set):
                    continue
            new_edges.append(e)
        return PlatformGraph(
            self.map_id, new_nodes, new_ladders, new_edges,
            portals=list(self.portals),
            has_life_data=self.has_life_data,
            mob_rate=self.mob_rate)

    def check_closed_loop(self, platform_ids=None, ladder_ids=None,
                          edge_penalty_fn=None) -> dict:
        """校验所选平台与绳梯在受限子图内是否能构成巡路闭环（强连通）。

        返回 {"ok": bool, "reason": str, "platforms": [...], "ladders": [...],
              "unreachable": [(from_id, to_id), ...]}。
        """
        sub = self.filter_subgraph(platform_ids, ladder_ids)
        pids = sorted(int(p) for p in sub.nodes.keys())
        lids = sorted(int(ld.id) for ld in sub.ladders)
        if not pids:
            return {"ok": False, "reason": "未选择有效平台",
                    "platforms": [], "ladders": lids, "unreachable": []}
        if len(pids) == 1:
            return {"ok": True, "reason": "单平台驻留可闭环",
                    "platforms": pids, "ladders": lids, "unreachable": []}
        # 构建过滤后的有向邻接表与反向邻接表（尊重 edge_penalty_fn 返回 inf 禁边）
        fwd: Dict[int, List[int]] = defaultdict(list)
        rev: Dict[int, List[int]] = defaultdict(list)
        for e in sub.edges:
            if edge_penalty_fn is not None:
                try:
                    pen = float(edge_penalty_fn(e) or 0.0)
                    if not math.isfinite(pen):
                        continue
                except (TypeError, ValueError):
                    pass
            u, v = int(e.from_id), int(e.to_id)
            if u in sub.nodes and v in sub.nodes:
                fwd[u].append(v)
                rev[v].append(u)

        def _bfs(adj: Dict[int, List[int]], start: int) -> set:
            seen = {start}
            stack = [start]
            while stack:
                cur = stack.pop()
                for nxt in adj.get(cur, ()):
                    if nxt not in seen:
                        seen.add(nxt)
                        stack.append(nxt)
            return seen

        root = pids[0]
        can_reach = _bfs(fwd, root)
        can_return = _bfs(rev, root)
        unreachable: List[Tuple[int, int]] = []
        for p in pids[1:]:
            if p not in can_reach:
                unreachable.append((root, p))
            if p not in can_return:
                unreachable.append((p, root))
        if not unreachable:
            return {"ok": True, "reason": "可以闭环",
                    "platforms": pids, "ladders": lids, "unreachable": []}
        pair_desc = "、".join("P%d→P%d" % (a, b) for a, b in unreachable[:3])
        return {"ok": False,
                "reason": "巡路无法闭环（%s 不可达）" % pair_desc,
                "platforms": pids, "ladders": lids, "unreachable": unreachable}

    def build_patrol_route(self, platform_ids, edge_penalty_fn=None) -> dict:
        """04 §5.2：勾选平台 → 相邻两两 A* → 闭环动作边链。

        输入按用户勾选顺序去重；输出 platforms（闭环顺序）、segments（每段边）、
        edges（拼平的动作边链）。任一段不可达时 ok=False，并把缺口写进 missing，
        由巡路状态机决定是跳过该平台还是整条路线作废。
        """
        loop: List[int] = []
        missing: List[int] = []
        for pid in platform_ids or []:
            try:
                pid = int(pid)
            except (TypeError, ValueError):
                continue
            if pid not in self.nodes:
                missing.append(pid)
                continue
            if pid not in loop:
                loop.append(pid)
        result = {"platforms": loop, "segments": [], "edges": [],
                  "ok": not missing, "missing": missing}
        if len(loop) < 2:
            return result
        edges: List[PlatformEdge] = []
        ok = result["ok"]
        for index, from_id in enumerate(loop):
            to_id = loop[(index + 1) % len(loop)]
            path = self.find_path(from_id, to_id, edge_penalty_fn=edge_penalty_fn)
            if path is None:
                ok = False
                result["segments"].append({"from_id": from_id, "to_id": to_id,
                                           "reachable": False, "edges": []})
                continue
            result["segments"].append({"from_id": from_id, "to_id": to_id,
                                       "reachable": True, "edges": path})
            edges.extend(path)
        result["edges"] = edges
        result["ok"] = ok
        return result

    def stats(self) -> dict:
        by_act: Dict[str, int] = defaultdict(int)
        for e in self.edges:
            by_act[e.action] += 1
        return {
            "platforms": len(self.nodes),
            "ladders": len(self.ladders),
            "edges": len(self.edges),
            "by_action": dict(by_act),
        }

    def to_cache_dict(self, map_data: Optional[dict] = None,
                      merge_short_platforms: bool = False,
                      enable_teleport: bool = True,
                      source_signature: Optional[dict] = None,
                      calibrations=None,
                      teleport_distance_px: float = TELEPORT_DISTANCE_PX) -> dict:
        """04 §6.1 cache_schema=2；只保存拓扑与标定，不保存运行时状态。"""
        data = map_data or {}
        minimap = data.get("miniMap", data.get("minimap"))
        fhs = data.get("footholds")
        if fhs is None:
            fhs = data.get("foothold") or []
        return {
            "cache_schema": 2,
            "map_id": self.map_id,
            "has_life_data": bool(self.has_life_data),
            "mob_rate": float(self.mob_rate),
            "nodes": [asdict(n) for n in self.nodes.values()],
            "ladders": [asdict(ld) for ld in self.ladders],
            "edges": [asdict(e) for e in self.edges],
            "portals": list(self.portals),
            "miniMap": minimap,
            "footholds": list(fhs),
            "calibrations": calibrations,
            "merge_short_platforms": bool(merge_short_platforms),
            "enable_teleport": bool(enable_teleport),
            "teleport_distance_px": float(teleport_distance_px),
            "source_signature": source_signature,
        }

    @classmethod
    def from_cache_dict(cls, payload: dict) -> "PlatformGraph":
        if not isinstance(payload, dict) or payload.get("cache_schema") != 2:
            raise ValueError("拓扑 cache_schema 不是 2")
        nodes = {}
        for raw_item in payload.get("nodes") or []:
            raw = dict(raw_item)
            if raw.get("spawn_x_range") is not None:
                raw["spawn_x_range"] = tuple(raw["spawn_x_range"])
            if raw.get("spawn_points") is not None:
                raw["spawn_points"] = [tuple(pt) for pt in raw["spawn_points"]]
            node = PlatformNode(**raw)
            nodes[node.id] = node
        ladders = [LadderRopeNode(**dict(raw)) for raw in payload.get("ladders") or []]
        edges = []
        tuple_fields = ("trigger_x_range", "takeoff_x_range", "landing_x_range")
        for item in payload.get("edges") or []:
            raw = dict(item)
            for key in tuple_fields:
                if raw.get(key) is not None:
                    raw[key] = tuple(raw[key])
            if raw.get("takeoff_candidates") is not None:
                raw["takeoff_candidates"] = [tuple(c) for c in raw["takeoff_candidates"]]
            edges.append(PlatformEdge(**raw))
        if not nodes or not isinstance(payload.get("portals", []), list):
            raise ValueError("拓扑缓存缺平台或 portals 损坏")
        return cls(str(payload.get("map_id", "")), nodes, ladders, edges,
                   portals=payload.get("portals") or [],
                   has_life_data=bool(payload.get("has_life_data", False)),
                   mob_rate=float(payload.get("mob_rate", 1.0) or 1.0))


class PlatformGraphBuilder:
    """从地图 JSON 构建 PlatformGraph。"""

    def __init__(self, merge_dy: float = MERGE_DY, merge_gap: float = MERGE_GAP,
                 max_jump_dx: float = MAX_RUN_JUMP_DX,
                 max_jump_up: float = MAX_JUMP_UP_DY,
                 enable_teleport: bool = True,
                 teleport_distance_px: float = TELEPORT_DISTANCE_PX,
                 merge_short_platforms: bool = False):
        self.merge_dy = merge_dy
        self.merge_gap = merge_gap
        self.max_jump_dx = max_jump_dx
        self.max_jump_up = max_jump_up
        self.enable_teleport = bool(enable_teleport)
        self.teleport_distance_px = max(0.0, float(teleport_distance_px))
        self.merge_short_platforms = bool(merge_short_platforms)

    # ---------- 对外入口 ----------
    @staticmethod
    def _extract_footholds(map_data: dict) -> List[dict]:
        fhs = map_data.get("footholds")
        if fhs is None:
            fhs = map_data.get("foothold")
        return list(fhs or [])

    @staticmethod
    def _extract_ladders(map_data: dict) -> List[dict]:
        lds = map_data.get("ladders")
        if lds is None:
            lds = map_data.get("ladderRope")
        return list(lds or [])

    @staticmethod
    def _extract_portals(map_data: dict) -> List[dict]:
        pts = map_data.get("portals")
        if pts is None:
            pts = map_data.get("portal")
        return list(pts or [])

    @staticmethod
    def _extract_life_mobs(map_data: dict) -> Tuple[bool, List[dict]]:
        life = map_data.get("life")
        if isinstance(life, dict):
            if "mobs" in life or "npcs" in life or "other" in life:
                return True, list(life.get("mobs") or [])
        elif isinstance(life, list):
            return True, [m for m in life
                          if isinstance(m, dict) and str(m.get("type", "")).lower() == "m"]
        return False, []

    def build(self, map_data: dict) -> PlatformGraph:
        map_id = str(map_data.get("map_id") or map_data.get("id") or "")
        raw = self._extract_footholds(map_data)
        chains = self._chain_footholds(raw)
        nodes = self._merge_chains(chains)
        nodes = self._merge_platform_pairs(nodes, map_id)
        if self.merge_short_platforms:
            nodes = self._merge_short_platforms(nodes)
        self._assign_layers(nodes)
        has_life_data, mob_rate = self._bind_life_mobs(nodes, map_data)
        ladders = self._build_ladders(self._extract_ladders(map_data), nodes)
        portals = self._extract_portals(map_data)
        edges = self._build_edges(nodes, ladders)
        if self.enable_teleport:
            edges.extend(self._portal_edges(map_id, nodes, portals))
        return PlatformGraph(map_id, {n.id: n for n in nodes}, ladders, edges,
                             portals=portals,
                             has_life_data=has_life_data,
                             mob_rate=mob_rate)

    def _bind_life_mobs(self, nodes: List[PlatformNode],
                        map_data: dict) -> Tuple[bool, float]:
        """把 sakaliliqu/map 的 life.mobs 静态刷怪点绑定到对应 PlatformNode。"""
        info = map_data.get("info") if isinstance(map_data.get("info"), dict) else {}
        try:
            mob_rate = float(info.get("mobRate", 1.0) or 1.0)
            if not math.isfinite(mob_rate) or mob_rate <= 0:
                mob_rate = 1.0
        except (TypeError, ValueError):
            mob_rate = 1.0
        mob_rate = min(10.0, max(0.25, mob_rate))
        has_life, mobs = self._extract_life_mobs(map_data)
        if not has_life:
            return False, mob_rate
        fh_to_node: Dict[int, PlatformNode] = {}
        for nd in nodes:
            for fid in nd.foothold_ids:
                fh_to_node[int(fid)] = nd
        respawn_acc: Dict[int, List[float]] = defaultdict(list)
        base_respawn_s = 7.0 / max(0.5, min(2.0, mob_rate))
        for m in mobs:
            if not isinstance(m, dict):
                continue
            if _as_bool(m.get("hide")):
                continue
            try:
                mt = float(m.get("mobTime", 0) or 0)
            except (TypeError, ValueError):
                mt = 0.0
            if not math.isfinite(mt):
                mt = 0.0
            if mt < 0.0:
                continue  # mobTime < 0 为一次性/不重生任务怪，不计入常规刷怪点与冷却
            nd: Optional[PlatformNode] = None
            fh_raw = m.get("fh")
            if fh_raw is not None:
                try:
                    nd = fh_to_node.get(int(fh_raw))
                except (TypeError, ValueError):
                    nd = None
            mx = m.get("x")
            my = m.get("cy", m.get("y"))
            try:
                fx = float(mx) if mx is not None else None
                fy = float(my) if my is not None else None
            except (TypeError, ValueError):
                fx = fy = None
            if fx is not None and not math.isfinite(fx):
                fx = None
            if fy is not None and not math.isfinite(fy):
                fy = None
            if nd is None and fx is not None and fy is not None:
                best_d = None
                for cand in nodes:
                    if not cand.contains_x(fx, pad=12.0):
                        continue
                    d = abs(cand.surface_y_at(fx) - fy)
                    if best_d is None or d < best_d:
                        best_d = d
                        nd = cand
                if best_d is None or best_d > 80.0:
                    nd = None
            if nd is None:
                continue
            nd.spawn_count += 1
            px = fx if fx is not None else 0.5 * (float(nd.x_min) + float(nd.x_max))
            py = float(nd.surface_y_at(px))
            if not math.isfinite(py):
                py = float(nd.y)
            nd.spawn_points.append((round(px, 1), round(py, 1)))
            rx0, rx1 = m.get("rx0"), m.get("rx1")
            try:
                _r0 = float(rx0) if rx0 is not None else px
                _r1 = float(rx1) if rx1 is not None else px
                if not math.isfinite(_r0):
                    _r0 = px
                if not math.isfinite(_r1):
                    _r1 = px
                lo_x = max(float(nd.x_min), min(float(nd.x_max), _r0))
                hi_x = max(float(nd.x_min), min(float(nd.x_max), _r1))
                if lo_x > hi_x:
                    lo_x, hi_x = hi_x, lo_x
            except (TypeError, ValueError):
                lo_x, hi_x = px, px
            if nd.spawn_x_range is None:
                nd.spawn_x_range = (lo_x, hi_x)
            else:
                nd.spawn_x_range = (min(nd.spawn_x_range[0], lo_x),
                                    max(nd.spawn_x_range[1], hi_x))
            eff_mt = min(mt, 60.0) if mt > 0.0 else base_respawn_s
            respawn_acc[nd.id].append(eff_mt)
        for nd in nodes:
            vals = respawn_acc.get(nd.id)
            if vals:
                svals = sorted(vals)
                mid_i = len(svals) // 2
                med = (svals[mid_i] if (len(svals) % 2 == 1)
                       else 0.5 * (svals[mid_i - 1] + svals[mid_i]))
                nd.respawn_s = round(med, 2)
        return True, mob_rate

    def _merge_short_platforms(self, nodes: List[PlatformNode],
                               short_width: float = 60.0) -> List[PlatformNode]:
        """P2-S2: 将碎短平台合并到同层紧邻平台，减少拓扑碎片与无意义微跳。"""
        if len(nodes) <= 1:
            return nodes
        dy_lim = max(12.0, float(self.merge_dy) * 1.5)
        gap_lim = max(24.0, float(self.merge_gap) * 2.5)
        work = list(nodes)
        merged_any = True
        while merged_any:
            merged_any = False
            for idx, nd in enumerate(work):
                if (nd.x_max - nd.x_min) >= short_width:
                    continue
                best_j = None
                best_gap = None
                for j, other in enumerate(work):
                    if j == idx:
                        continue
                    if abs(float(other.y) - float(nd.y)) > dy_lim:
                        continue
                    gap = max(0.0, max(nd.x_min - other.x_max, other.x_min - nd.x_max))
                    if gap <= gap_lim and (best_gap is None or gap < best_gap):
                        best_gap = gap
                        best_j = j
                if best_j is not None:
                    host = work[best_j]
                    host.x_min = min(host.x_min, nd.x_min)
                    host.x_max = max(host.x_max, nd.x_max)
                    host.length = host.x_max - host.x_min
                    host.foothold_ids = list(host.foothold_ids) + list(nd.foothold_ids)
                    host.raw_lines = list(host.raw_lines) + list(nd.raw_lines)
                    host.forbid_fall_down = bool(host.raw_lines) and all(
                        _as_bool(ln.get("forbidFallDown")) for ln in host.raw_lines)
                    work.pop(idx)
                    merged_any = True
                    break
        for new_id, nd in enumerate(work, 1):
            nd.id = new_id
        return work

    # ---------- 1. foothold 预处理 ----------
    def _chain_footholds(self, raw: List[dict]) -> List[List[dict]]:
        """过滤垂直墙体后，每个水平段单独成链。

        注意：本作 maps/*.json 的 next/prev 指针不可靠（实测存在 next 跳回
        全图另一端的环），不能用于串链；真正的平台聚交由 _merge_chains 的
        几何聚类（同 y 层 + x 紧邻）完成。
        """
        out: List[List[dict]] = []
        for f in raw:
            if not isinstance(f, dict) or _as_bool(f.get("is_wall")):
                continue
            try:
                x1, y1 = float(f["x1"]), float(f["y1"])
                x2, y2 = float(f["x2"]), float(f["y2"])
            except (KeyError, TypeError, ValueError):
                continue
            if not (math.isfinite(x1) and math.isfinite(y1)
                    and math.isfinite(x2) and math.isfinite(y2)):
                continue
            if abs(x2 - x1) < 2.0:
                continue                     # 垂直墙体，不可站立
            out.append([f])
        return out

    # ---------- 2. 同层合并 ----------
    def _merge_chains(self, chains: List[List[dict]]) -> List[PlatformNode]:
        """每条链先算边界与平均 y；再按「同 y 层 + 水平紧邻」合并。

        关键：合并组的 y 固定为组内第一条链的 y，绝不随合并反复取平均——
        否则 y 会漂移，把不同高度的平台吞成一整条贯穿全图的巨块（严重误判）。
        """
        items: List[List] = []            # [x_min, x_max, y, lines, fh_ids]
        for chain in chains:
            xs, ys, lines, fh_ids = [], [], [], []
            for f in chain:
                x1, y1 = float(f["x1"]), float(f["y1"])
                x2, y2 = float(f["x2"]), float(f["y2"])
                xs += [x1, x2]
                ys += [y1, y2]
                ln = {"x1": x1, "y1": y1, "x2": x2, "y2": y2}
                if _as_bool(f.get("forbidFallDown")):
                    ln["forbidFallDown"] = True
                lines.append(ln)
                if "id" in f and f["id"] is not None:
                    try:
                        fh_ids.append(int(f["id"]))
                    except (TypeError, ValueError):
                        pass
            x_min, x_max = int(min(xs)), int(max(xs))
            if x_max - x_min < 1:
                continue
            y = int(round(sum(ys) / len(ys)))
            items.append([x_min, x_max, y, lines, fh_ids])

        step = max(1.0, float(self.merge_dy))
        # 先按 y 层分桶，再在桶内按 x 排序 → 只与紧邻同层段合并，杜绝跨层吞并
        items.sort(key=lambda it: (round(it[2] / step), it[0]))
        groups: List[List] = []
        for x_min, x_max, y, lines, fh_ids in items:
            key = round(y / step)
            if groups:
                g = groups[-1]
                gkey = round(g[2] / step)
                if key == gkey and (x_min - g[1]) <= self.merge_gap:
                    g[1] = max(g[1], x_max)      # 只扩右边界，y 保持不变
                    g[3] += lines
                    g[4] += fh_ids
                    continue
            groups.append([x_min, x_max, y, list(lines), list(fh_ids)])

        nodes: List[PlatformNode] = []
        for x_min, x_max, y, lines, fh_ids in groups:
            if x_max - x_min < 1:
                continue
            forbid_all = bool(lines) and all(_as_bool(ln.get("forbidFallDown")) for ln in lines)
            nodes.append(PlatformNode(
                id=len(nodes) + 1, x_min=x_min, x_max=x_max, y=y,
                foothold_ids=fh_ids, raw_lines=lines,
                forbid_fall_down=forbid_all))
        return nodes

    # ---------- 斜坡连续面（平台与斜坡端点相接 → 直接走，不用跳） ----------
    WALK_TOUCH_X_TOL = 2.0     # 端点 x 相接容差
    WALK_TOUCH_Y_TOL = 4.0     # 端点 y 相接容差

    def _walk_touch_side(self, a: PlatformNode, b: PlatformNode) -> Optional[int]:
        """a 与 b 在端点处首尾相接（同点同高，如平台端头接斜坡）→ 返回可走方向。

        +1 表示向右从 a 走到 b；-1 表示向左。地图 JSON 里的斜 foothold 被
        _merge_chains 切成独立节点（y 取两端均值），若不特判就会给它建 JUMP 边、
        实机跳闸撞台沿/贴边滑回；这种连续面其实只要按住方向走过去即可。
        """
        if abs(float(b.x_min) - float(a.x_max)) <= self.WALK_TOUCH_X_TOL:
            try:
                ya = a.surface_y_at(float(a.x_max))
                yb = b.surface_y_at(float(b.x_min))
            except Exception:
                ya = yb = None
            if ya is not None and abs(float(ya) - float(yb)) <= self.WALK_TOUCH_Y_TOL:
                return 1
        if abs(float(a.x_min) - float(b.x_max)) <= self.WALK_TOUCH_X_TOL:
            try:
                ya = a.surface_y_at(float(a.x_min))
                yb = b.surface_y_at(float(b.x_max))
            except Exception:
                ya = yb = None
            if ya is not None and abs(float(ya) - float(yb)) <= self.WALK_TOUCH_Y_TOL:
                return -1
        return None

    def _walk_edge(self, a: PlatformNode, b: PlatformNode, direction: int) -> PlatformEdge:
        """连续面直走边（不跳）：从 a 走到 b 的中部，落地高度取 b 表面插值。"""
        landing_x = 0.5 * (float(b.x_min) + float(b.x_max))
        edge_x = float(a.x_max) if direction > 0 else float(a.x_min)
        walk_dist = abs(landing_x - edge_x)
        return PlatformEdge(
            from_id=a.id, to_id=b.id,
            action=ACT_WALK_RIGHT if direction > 0 else ACT_WALK_LEFT,
            cost=0.25 + walk_dist / MOVE_SPEED_PX_S,
            trigger_x=edge_x, takeoff_x=edge_x,
            takeoff_y=float(a.surface_y_at(edge_x)),
            landing_x=landing_x,
            landing_x_range=(float(b.x_min), float(b.x_max)),
            target_y=float(b.surface_y_at(landing_x)),
            description=("走斜坡→ P%d->P%d" if direction > 0 else "走斜坡← P%d->P%d")
                        % (a.id, b.id))

    def _merge_platform_pairs(self, nodes: List[PlatformNode], map_id: str) -> List[PlatformNode]:
        """按 PLATFORM_MERGE_PAIRS 把同一物理平台的拆分节点合并（x 取并、raw_lines 拼接）。

        平台对引用的是 _merge_chains 之后的原始 id；合并后统一重新顺序编号 1..M，
        梯绳绑定和建边都在合并后的节点上做。
        """
        pairs = (PLATFORM_MERGE_PAIRS.get(str(map_id or ""))
                 or PLATFORM_MERGE_PAIRS.get(normalize_map_id(map_id)))
        if not pairs:
            return nodes
        by_id = {n.id: n for n in nodes}
        parent: Dict[int, int] = {}

        def _find(a: int) -> int:
            while parent.get(a, a) != a:
                parent[a] = parent.get(parent[a], parent[a])
                a = parent[a]
            return a

        merged_any = False
        for a, b in pairs:
            a, b = int(a), int(b)
            if a == b or a not in by_id or b not in by_id:
                continue
            ra, rb = _find(a), _find(b)
            if ra != rb:
                parent[rb] = ra
                merged_any = True
        if not merged_any:
            return nodes
        groups: Dict[int, PlatformNode] = {}
        members: Dict[int, List[PlatformNode]] = {}
        order: List[PlatformNode] = []
        for n in nodes:
            root = _find(n.id)
            g = groups.get(root)
            if g is None:
                g = PlatformNode(id=root, x_min=n.x_min, x_max=n.x_max, y=n.y,
                                 raw_lines=list(n.raw_lines),
                                 foothold_ids=list(n.foothold_ids),
                                 forbid_fall_down=n.forbid_fall_down)
                groups[root] = g
                members[root] = [n]
                order.append(g)
            else:
                g.x_min = min(g.x_min, n.x_min)
                g.x_max = max(g.x_max, n.x_max)
                g.raw_lines.extend(n.raw_lines)
                g.foothold_ids.extend(n.foothold_ids)
                g.forbid_fall_down = g.forbid_fall_down and n.forbid_fall_down
                members[root].append(n)
        for i, g in enumerate(order, 1):
            g.id = i
            g.length = g.x_max - g.x_min
        # 2026-12-20：合并节点 y 取全部 raw_lines 的竖直中点。高差大的连续斜坡
        # （104030001 合并后 995~1115）若沿用首段 y（1025）会偏 30~90px，影响
        # node.y 口径的判定；水平合并（40001）各段 y 相同，中点不变。
        for g in groups.values():
            _ys = []
            for ln in g.raw_lines:
                try:
                    _ys.append(float(ln["y1"]))
                    _ys.append(float(ln["y2"]))
                except (KeyError, TypeError, ValueError):
                    continue
            if _ys:
                g.y = int(round(0.5 * (min(_ys) + max(_ys))))
        # 合并后补桥：成员间的缺口补一段水平线，画布叠加（读 raw_lines）才显示为连续平台
        for root, g in groups.items():
            ms = sorted(members[root], key=lambda nd: nd.x_min)
            for a, b in zip(ms, ms[1:]):
                if b.x_min - a.x_max > 0.5:
                    g.raw_lines.append({"x1": float(a.x_max), "y1": float(g.y),
                                        "x2": float(b.x_min), "y2": float(g.y)})
        return order

    def _assign_layers(self, nodes: List[PlatformNode]) -> None:
        """层级：自底向上（y 大 → 1）。"""
        levels = sorted({nd.y for nd in nodes}, reverse=True)
        for nd in nodes:
            nd.layer = sum(1 for v in levels if v > nd.y) + 1

    # ---------- 3. 梯绳 ----------
    def _build_ladders(self, raw_ladders: List[dict],
                       nodes: List[PlatformNode]) -> List[LadderRopeNode]:
        out: List[LadderRopeNode] = []
        for i, ld in enumerate(raw_ladders):
            try:
                fx = float(ld["x"])
                fy1 = float(ld["y1"])
                fy2 = float(ld["y2"])
            except (KeyError, TypeError, ValueError):
                continue
            if not (math.isfinite(fx) and math.isfinite(fy1) and math.isfinite(fy2)):
                continue
            x = int(round(fx))
            top = int(round(min(fy1, fy2)))
            bot = int(round(max(fy1, fy2)))
            is_lad = _as_bool(ld.get("l")) if "l" in ld else (str(ld.get("kind", "")).lower() == "ladder")
            node = LadderRopeNode(id=i + 1, x=x, y1=top, y2=bot,
                                  is_ladder=is_lad)
            # 文档 04 §4.3：梯绳 X 必须落在平台 [x_min, x_max] 之间（不加外扩），
            # 底端高差 [-35,+35]，顶端高差 [-20,+40]。之前用 pad=20 把「同层平台
            # 合并缝隙 20px」误用到梯绳绑定上，导致 x=149 / 平台只到 129 的梯子
            # 也生成了边（30000 的 P9→P3），实机上去一次掉一次。
            best_bot_dy = None
            best_top_dy = None
            for nd in nodes:
                if not nd.contains_x(x):
                    continue
                sy = nd.surface_y_at(x)
                d_bot = bot - sy
                d_top = top - sy
                if LADDER_BOTTOM_DY_MIN <= d_bot <= LADDER_BOTTOM_DY_MAX:
                    if best_bot_dy is None or abs(d_bot) < best_bot_dy:
                        best_bot_dy = abs(d_bot)
                        node.bottom_platform_id = nd.id
                if LADDER_TOP_DY_MIN <= d_top <= LADDER_TOP_DY_MAX:
                    if best_top_dy is None or abs(d_top) < best_top_dy:
                        best_top_dy = abs(d_top)
                        node.top_platform_id = nd.id
            out.append(node)
        return out

    # ---------- 4. 动作边 ----------
    @staticmethod
    def _line_y(line: dict, x: float) -> float:
        x1, y1 = float(line["x1"]), float(line["y1"])
        x2, y2 = float(line["x2"]), float(line["y2"])
        if abs(x2 - x1) < 1e-9:
            return min(y1, y2)
        return y1 + (x - x1) / (x2 - x1) * (y2 - y1)

    @staticmethod
    def _raw_interval(line: dict, margin: float) -> Optional[Tuple[float, float]]:
        lo = min(float(line["x1"]), float(line["x2"])) + margin
        hi = max(float(line["x1"]), float(line["x2"])) - margin
        return (lo, hi) if hi >= lo else None

    def _takeoff_gate(self, line: dict, direction: int) -> Optional[Tuple[float, float]]:
        """在源 raw foothold 上取距实际线段边缘 10~35px 的安全门控。"""
        safe = self._raw_interval(line, TAKEOFF_NEAR)
        if safe is None:
            return None
        lo, hi = safe
        raw_lo = min(float(line["x1"]), float(line["x2"]))
        raw_hi = max(float(line["x1"]), float(line["x2"]))
        if direction > 0:
            lo = max(lo, raw_hi - TAKEOFF_FAR)
            hi = min(hi, raw_hi - TAKEOFF_NEAR)
        else:
            lo = max(lo, raw_lo + TAKEOFF_NEAR)
            hi = min(hi, raw_lo + TAKEOFF_FAR)
        return (lo, hi) if hi >= lo else None

    def _landing_on_raw(self, launch_x: float, source_y: float,
                        target_line: dict, direction: int):
        """解析求抛物线下降支与目标斜坡线段的精确交点；落点须在 8px 安全区内。"""
        safe = self._raw_interval(target_line, LAND_SAFE)
        if safe is None:
            return None
        safe_lo, safe_hi = safe
        x1, y1 = float(target_line["x1"]), float(target_line["y1"])
        x2, y2 = float(target_line["x2"]), float(target_line["y2"])
        if abs(x2 - x1) < 1e-9:
            return None
        slope = (y2 - y1) / (x2 - x1)
        y_at_launch = y1 + slope * (launch_x - x1)
        apex_t = -JUMP_VY0 / JUMP_G
        candidates = []
        # 1) 水平推进段 t ∈ [apex_t, JUMP_MAX_AIR_S]：解析二次方程精确求交
        a_coef = 0.5 * JUMP_G
        b_coef = JUMP_VY0 - slope * direction * JUMP_VX
        c_coef = source_y - y_at_launch
        for t in self._quadratic_roots(a_coef, b_coef, c_coef):
            if apex_t - 1e-6 <= t <= JUMP_MAX_AIR_S + 1e-6:
                # 必须从斜坡上方落到斜坡表面（相对法向速度向下 > 0），拒绝从下往上穿斜坡
                if (JUMP_VY0 + JUMP_G * t - direction * JUMP_VX * slope) <= 0.0:
                    continue
                lx = launch_x + direction * JUMP_VX * min(t, JUMP_MAX_AIR_S)
                if safe_lo - 1e-6 <= lx <= safe_hi + 1e-6:
                    ly = self._line_y(target_line, lx)
                    candidates.append((t, lx, ly))
        # 2) 超过 0.5s 后的垂直下落段：x 固定在 launch_x + direction * JUMP_VX * 0.5
        x_end = launch_x + direction * JUMP_VX * JUMP_MAX_AIR_S
        if safe_lo - 1e-6 <= x_end <= safe_hi + 1e-6:
            ly = self._line_y(target_line, x_end)
            air = jump_air_time(source_y, ly)
            if air is not None and air >= JUMP_MAX_AIR_S - 1e-6:
                candidates.append((air, x_end, ly))
        if not candidates:
            return None
        air, landing_x, target_y = min(candidates, key=lambda item: item[0])
        return landing_x, target_y, air, min(landing_x - safe_lo, safe_hi - landing_x)

    @staticmethod
    def _quadratic_roots(a: float, b: float, c: float) -> List[float]:
        if abs(a) < 1e-12:
            return [] if abs(b) < 1e-12 else [-c / b]
        disc = b * b - 4.0 * a * c
        if disc < 0:
            return []
        root = math.sqrt(max(0.0, disc))
        return [(-b - root) / (2.0 * a), (-b + root) / (2.0 * a)]

    def _jump_hits_raw(self, launch_x: float, source_y: float, air_time: float,
                       direction: int, line: dict) -> bool:
        """求抛物线与中间 raw 线段的下降支交点，忽略上升穿板。"""
        horizontal_end = min(JUMP_MAX_AIR_S, air_time)
        raw_lo = min(float(line["x1"]), float(line["x2"]))
        raw_hi = max(float(line["x1"]), float(line["x2"]))
        x1, x2 = float(line["x1"]), float(line["x2"])
        dx = x2 - x1
        if abs(dx) < 1e-9:
            return False
        slope = (float(line["y2"]) - float(line["y1"])) / dx
        intercept = float(line["y1"]) - slope * x1
        # y_character(t) - y_surface(x(t)) = 0，水平推进阶段。
        roots = self._quadratic_roots(
            0.5 * JUMP_G,
            JUMP_VY0 - direction * JUMP_VX * slope,
            source_y - slope * launch_x - intercept)
        apex = -JUMP_VY0 / JUMP_G
        for t in roots:
            if t <= max(1e-6, apex) or t > horizontal_end + 1e-6:
                continue
            if t >= air_time - 1e-5:
                continue
            x = launch_x + direction * JUMP_VX * t
            if raw_lo - 1e-6 <= x <= raw_hi + 1e-6:
                relative_vy = JUMP_VY0 + JUMP_G * t - direction * JUMP_VX * slope
                if relative_vy > 0:
                    return True
        # 0.5s 后水平推进停止，继续在同一 X 垂直下落。
        if air_time > JUMP_MAX_AIR_S:
            x = launch_x + direction * JUMP_VX * JUMP_MAX_AIR_S
            if raw_lo - 1e-6 <= x <= raw_hi + 1e-6:
                surface_y = self._line_y(line, x)
                t = jump_air_time(source_y, surface_y)
                if (t is not None and JUMP_MAX_AIR_S - 1e-6 <= t < air_time - 1e-5
                        and t >= apex):
                    return True
        return False

    def _jump_intercepted(self, launch_x: float, source_y: float, air_time: float,
                          direction: int, nodes: List[PlatformNode],
                          src_id: int, tgt_id: int) -> bool:
        for nd in nodes:
            if nd.id in (src_id, tgt_id):
                continue
            lines = nd.raw_lines or [{
                "x1": nd.x_min, "y1": nd.y, "x2": nd.x_max, "y2": nd.y}]
            for line in lines:
                if self._jump_hits_raw(launch_x, source_y, air_time, direction, line):
                    return True
        return False

    def _side_jump_edge(self, a: PlatformNode, b: PlatformNode,
                        nodes: List[PlatformNode], direction: int,
                        long_drop: bool = False) -> Optional[PlatformEdge]:
        """按源/目标 raw foothold 枚举普通侧跳或长落差跳。"""
        good: List[dict] = []
        for source_line in a.raw_lines:
            gate = self._takeoff_gate(source_line, direction)
            if gate is None:
                continue
            gate_width = gate[1] - gate[0]
            for launch_x in _gate_samples(*gate):
                source_y = self._line_y(source_line, launch_x)
                for target_line in b.raw_lines:
                    solved = self._landing_on_raw(launch_x, source_y, target_line, direction)
                    if solved is None:
                        continue
                    landing_x, target_y, air, landing_margin = solved
                    signed_up = source_y - target_y
                    if not long_drop and not (-MAX_JUMP_DOWN_DY <= signed_up <= self.max_jump_up):
                        continue
                    if signed_up > 1.0:
                        # 2026-12-17 #37：上升侧跳「过沿高度」约束（带起跳延迟）——
                        # 到目标近沿时的高度必须 ≥ 上升高度 + 裕量，否则过沿撞墙掉层。
                        _tlo = min(float(target_line["x1"]), float(target_line["x2"]))
                        _thi = max(float(target_line["x1"]), float(target_line["x2"]))
                        _near_x = _tlo if direction > 0 else _thi
                        _rise = source_y - self._line_y(target_line, _near_x)
                        if _rise > 0.0:
                            _dist_edge = (_near_x - launch_x if direction > 0
                                          else launch_x - _near_x)
                            _t_edge = max(
                                0.0, _dist_edge / JUMP_VX - SIDE_JUMP_TAKEOFF_DELAY_S)
                            _h_edge = -(
                                JUMP_VY0 * _t_edge + 0.5 * JUMP_G * _t_edge * _t_edge)
                            if _h_edge < _rise + SIDE_JUMP_CLEAR_MARGIN:
                                continue
                    if self._jump_intercepted(launch_x, source_y, air, direction,
                                              nodes, a.id, b.id):
                        continue
                    gap = (max(0.0, b.x_min - a.x_max) if direction > 0
                           else max(0.0, a.x_min - b.x_max))
                    gate_score = min(1.0, gate_width / 25.0)
                    landing_score = min(1.0, max(0.0, landing_margin) / 25.0)
                    gap_score = 1.0 - min(1.0, gap / max(1.0, self.max_jump_dx))
                    confidence = 0.35 * gate_score + 0.45 * landing_score + 0.20 * gap_score
                    good.append({
                        "launch_x": launch_x, "source_y": source_y,
                        "landing_x": landing_x, "target_y": target_y,
                        "confidence": confidence, "gap": gap,
                        "signed_up": signed_up,
                    })
        if not good:
            return None
        best = max(good, key=lambda c: (c["confidence"], -c["gap"]))
        takeoff_range = (min(c["launch_x"] for c in good),
                         max(c["launch_x"] for c in good))
        landing_range = (min(c["landing_x"] for c in good),
                         max(c["landing_x"] for c in good))
        side = "RIGHT" if direction > 0 else "LEFT"
        if long_drop:
            action = ACT_JUMP_RIGHT_LONG_DROP if direction > 0 else ACT_JUMP_LEFT_LONG_DROP
            cost = LONG_DROP_BASE_COST + natural_fall_time(max(0.0, b.y - a.y))
            label = f"{side}长落差跳"
        else:
            action = ACT_JUMP_RIGHT if direction > 0 else ACT_JUMP_LEFT
            cost = (0.85 + best["gap"] / MOVE_SPEED_PX_S
                    + max(0.0, -best["signed_up"]) / 450.0)
            label = "右跳" if direction > 0 else "左跳"
        confidence = round(best["confidence"], 3)
        return PlatformEdge(
            from_id=a.id, to_id=b.id, action=action, cost=cost,
            trigger_x=best["launch_x"], trigger_x_range=takeoff_range,
            takeoff_x=best["launch_x"], takeoff_x_range=takeoff_range,
            takeoff_y=best["source_y"], landing_x=best["landing_x"],
            landing_x_range=landing_range, target_y=best["target_y"],
            confidence=confidence,
            description=(f"{label} P{a.id}->P{b.id} gap={best['gap']:.0f} "
                         f"dy={best['signed_up']:.0f} conf={confidence:.3f}"))

    def _natural_drop_edge(self, a: PlatformNode, b: PlatformNode,
                           nodes: List[PlatformNode], direction: int) -> Optional[PlatformEdge]:
        edge_x = float(a.x_max) if direction > 0 else float(a.x_min)
        exit_x = a.x_max + 4.0 if direction > 0 else a.x_min - 4.0
        if direction > 0 and b.x_max < exit_x:
            return None
        if direction < 0 and b.x_min > exit_x:
            return None
        safe_lo, safe_hi = b.x_min + LAND_SAFE, b.x_max - LAND_SAFE
        if safe_hi < safe_lo:
            return None
        if direction > 0:
            if exit_x > safe_hi:
                return None
            landing_x = max(safe_lo, exit_x)
            distance = landing_x - exit_x
        else:
            if exit_x < safe_lo:
                return None
            landing_x = min(safe_hi, exit_x)
            distance = exit_x - landing_x
        src_y = float(a.surface_y_at(edge_x))
        tgt_y = float(b.surface_y_at(landing_x))
        ddy = tgt_y - src_y
        if ddy < WALK_DROP_MIN_DY:
            return None
        fall = natural_fall_time(ddy)
        if distance > MOVE_SPEED_PX_S * fall + 16.0:
            return None
        blocked = self._blocked(exit_x, src_y, tgt_y, nodes, a.id, b.id)
        if blocked:
            # 文档 04 §4.4：仅深层自然下落被截获时，改试抛物线长落差跳。
            if ddy > 300:
                return self._side_jump_edge(a, b, nodes, direction, long_drop=True)
            return None
        action = ACT_WALK_RIGHT_DROP if direction > 0 else ACT_WALK_LEFT_DROP
        side = "右" if direction > 0 else "左"
        return PlatformEdge(
            from_id=a.id, to_id=b.id, action=action,
            cost=WALK_DROP_BASE_COST + fall, trigger_x=exit_x,
            trigger_x_range=(exit_x, exit_x), takeoff_x=exit_x,
            takeoff_x_range=(exit_x, exit_x), takeoff_y=src_y,
            landing_x=landing_x, landing_x_range=(landing_x, landing_x),
            target_y=tgt_y,
            description=f"下走{side} P{a.id}->P{b.id} dy={ddy:.0f} fall={fall:.3f}s")

    def _jump_grab_edge(self, a: PlatformNode, ld: LadderRopeNode,
                        nodes: Optional[List[PlatformNode]] = None) -> Optional[PlatformEdge]:
        """视频 V1：从平台抛物线起跳，仅在抓点落入绳高窗且无中途遮挡时连边。

        已落在本平台上的绳梯直接走 CLIMB_UP，不再生成更低 cost 的 JUMP_GRAB
        抢占正常爬梯。
        """
        if ld.top_platform_id is None or ld.top_platform_id == a.id:
            return None
        if ld.bottom_platform_id == a.id:
            return None
        good: List[dict] = []
        for source_line in a.raw_lines:
            safe = self._raw_interval(source_line, TAKEOFF_NEAR)
            if safe is None:
                continue
            for launch_x in _gate_samples(*safe):
                source_y = self._line_y(source_line, launch_x)
                delta = ld.x - launch_x
                direction = 1 if delta > 0 else -1
                adx = abs(delta)
                # 观察-9：起跳点贴着绳子时（Δx 极小）横向几乎没有可调空间，
                # t* 也小到 0.1s 级，抓没抓住全靠游戏吸附 → 这种起跳点不建边。
                if adx < JUMP_GRAB_DX_MIN:
                    continue
                # 方案-1（视频 2:00）：抓绳时刻由分段加速模型反解，不再 Δx/匀速；
                # 这样 y(t) 与真实弹道一致，[y1,y2] 过滤出来的就是「有效起跳窗」。
                t = jump_time_for(delta)
                if not 1e-6 < t <= JUMP_GRAB_MAX_AIR_S:
                    continue
                grab_y = jump_y_at(source_y, t)
                if not ld.y1 <= grab_y <= ld.y2:
                    continue
                if nodes and self._jump_grab_occluded(
                        launch_x, source_y, direction, t, nodes,
                        a.id, ld.top_platform_id):
                    continue
                height_margin = min(grab_y - ld.y1, ld.y2 - grab_y)
                gate_score = min(1.0, (safe[1] - safe[0]) / 25.0)
                height_score = min(1.0, max(0.0, height_margin) / 40.0)
                # 观察-9：距离分——落在健康带内满分，偏近/偏远线性衰减（远离 40px 归零）。
                _lo, _hi = JUMP_GRAB_DX_PREF
                if adx < _lo:
                    dist_score = max(0.0, (adx - JUMP_GRAB_DX_MIN) / (_lo - JUMP_GRAB_DX_MIN))
                elif adx > _hi:
                    dist_score = max(0.0, 1.0 - (adx - _hi) / 40.0)
                else:
                    dist_score = 1.0
                good.append({
                    "launch_x": launch_x, "source_y": source_y,
                    "grab_y": grab_y, "t": t, "direction": direction,
                    "confidence": (0.25 * gate_score + 0.45 * height_score
                                   + 0.30 * dist_score),
                })
        if not good:
            return None
        best = max(good, key=lambda c: c["confidence"])
        # 只取与最优起跳同侧的合法起跳带，避免左右两侧合并把绳轴正下方死区包进去
        same_side = [c for c in good if c["direction"] == best["direction"]]
        takeoff_range = (min(c["launch_x"] for c in same_side),
                         max(c["launch_x"] for c in same_side))
        # 有效起跳窗的全体候选：同一 launch_x 可能来自多条 raw line，取最高分。
        _cmap: Dict[float, float] = {}
        for c in good:
            _k = round(float(c["launch_x"]), 1)
            _cmap[_k] = max(_cmap.get(_k, 0.0), float(c["confidence"]))
        cands = sorted(_cmap.items())
        confidence = round(best["confidence"], 3)
        climb_after_grab_s = max(0.0, float(best["grab_y"]) - float(ld.y1)) / 80.0
        return PlatformEdge(
            from_id=a.id, to_id=ld.top_platform_id, action=ACT_JUMP_GRAB,
            cost=JUMP_GRAB_BASE_COST + best["t"] + climb_after_grab_s,
            trigger_x=float(ld.x),
            trigger_x_range=(float(ld.x), float(ld.x)),
            # 起跳点不再预计算：运行时按卡尔曼连续位置 + 抛物线正向弹道实时反解
            # （视频 f76 / 1:00~1:29）。构图只回答「这条边存在」与「绳在哪」，
            # takeoff_x_range 仅作实时反解失败时的兜底校验窗。
            takeoff_x=None, takeoff_x_range=takeoff_range,
            takeoff_y=best["source_y"], landing_x=float(ld.x),
            landing_x_range=(float(ld.x), float(ld.x)), target_y=best["grab_y"],
            ladder_id=ld.id, target_ladder_id=ld.id, is_rope=not ld.is_ladder,
            confidence=confidence,
            rope_y_top=float(ld.y1), rope_y_bot=float(ld.y2),
            grab_t=float(best["t"]),
            takeoff_candidates=cands,
            description=(f"跳抓 L{ld.id} P{a.id}->P{ld.top_platform_id} "
                         f"t={best['t']:.3f}s grab_y={best['grab_y']:.1f} "
                         f"y界=[{ld.y1:.1f},{ld.y2:.1f}] "
                         f"conf={confidence:.3f}"))

    def _jump_grab_occluded(self, launch_x: float, source_y: float,
                            direction: int, grab_t: float,
                            nodes: List[PlatformNode],
                            src_id: int, tgt_id: int) -> bool:
        """检查跳抓下降支在到达绳轴前是否会被第三方平台截获。"""
        apex_t = -JUMP_VY0 / JUMP_G
        if grab_t <= apex_t + 1e-4:
            return False
        t_acc = JUMP_V_MAX / JUMP_A_PUSH
        t = apex_t + 0.02
        while t < grab_t - 0.01:
            dx = (0.5 * JUMP_A_PUSH * t * t if t <= t_acc
                  else JUMP_V_MAX * t - 0.5 * JUMP_V_MAX * JUMP_V_MAX / JUMP_A_PUSH)
            x = launch_x + direction * dx
            y = jump_y_at(source_y, t)
            y_prev = jump_y_at(source_y, max(apex_t, t - 0.02))
            for nd in nodes:
                if nd.id in (src_id, tgt_id):
                    continue
                if not nd.contains_x(x):
                    continue
                sy = nd.surface_y_at(x)
                if y_prev - 2.0 <= sy <= y + 2.0:
                    return True
            t += 0.02
        return False

    def _rope_jump_edges(self, ladders: List[LadderRopeNode]) -> List[PlatformEdge]:
        """视频 V2：两绳高度窗与抛物线联合求 source takeoff_y。"""
        edges: List[PlatformEdge] = []
        ropes = [ld for ld in ladders if not ld.is_ladder]
        for src in ropes:
            if src.top_platform_id is None:
                continue
            for dst in ropes:
                if src.id == dst.id or dst.top_platform_id is None:
                    continue
                if src.top_platform_id == dst.top_platform_id:
                    continue
                dx = dst.x - src.x
                if dx == 0:
                    continue
                t = abs(dx) / JUMP_VX
                if t > JUMP_MAX_AIR_S:
                    continue
                ballistic = JUMP_VY0 * t + 0.5 * JUMP_G * t * t
                # src_y + ballistic ∈ dst 窗，同时 src_y 必须位于 src 窗。
                lo = max(float(src.y1), float(dst.y1) - ballistic)
                hi = min(float(src.y2), float(dst.y2) - ballistic)
                if hi < lo:
                    continue
                takeoff_y = 0.5 * (lo + hi)
                target_y = takeoff_y + ballistic
                direction = 1 if dx > 0 else -1
                action = ACT_ROPE_JUMP_RIGHT if direction > 0 else ACT_ROPE_JUMP_LEFT
                confidence = round(min(1.0, (hi - lo) / 40.0), 3)
                src_descend_s = max(0.0, takeoff_y - float(src.y1)) / 100.0
                dst_climb_s = max(0.0, target_y - float(dst.y1)) / 80.0
                edges.append(PlatformEdge(
                    from_id=src.top_platform_id, to_id=dst.top_platform_id,
                    action=action,
                    cost=ROPE_JUMP_BASE_COST + t + src_descend_s + dst_climb_s,
                    trigger_x=float(src.x), trigger_x_range=(float(src.x), float(src.x)),
                    takeoff_x=float(src.x), takeoff_x_range=(float(src.x), float(src.x)),
                    takeoff_y=takeoff_y, landing_x=float(dst.x),
                    landing_x_range=(float(dst.x), float(dst.x)), target_y=target_y,
                    ladder_id=src.id, target_ladder_id=dst.id, is_rope=True,
                    confidence=confidence,
                    description=(f"双绳侧跳 L{src.id}->L{dst.id} t={t:.3f}s "
                                 f"takeoff_y={takeoff_y:.1f} target_y={target_y:.1f}")))
        return edges

    @staticmethod
    def _portal_type(portal: dict) -> int:
        try:
            return int(portal.get("type", portal.get("pt", -1)))
        except (TypeError, ValueError):
            return -1

    @staticmethod
    def _portal_platform(portal: dict, nodes: List[PlatformNode]) -> Optional[PlatformNode]:
        try:
            x, y = float(portal["x"]), float(portal["y"])
        except (KeyError, TypeError, ValueError):
            return None
        candidates = [nd for nd in nodes if nd.contains_x(x, pad=6)]
        if not candidates:
            return None
        nd = min(candidates, key=lambda n: abs(n.surface_y_at(x) - y))
        return nd if abs(nd.surface_y_at(x) - y) <= 60 else None

    def _portal_edges(self, map_id: str, nodes: List[PlatformNode],
                      portals: List[dict]) -> List[PlatformEdge]:
        """同图可见 pt/type=2 门按 pn→tn 成对连边；原始 portals 另行完整保留。"""
        edges: List[PlatformEdge] = []
        visible = [p for p in portals if self._portal_type(p) == 2]
        seen = set()
        norm_mid = normalize_map_id(map_id)
        for source in visible:
            target_map = source.get("toMap", source.get("tm"))
            target_name = source.get("toName", source.get("tn"))
            if target_map is None or target_name is None:
                continue
            if str(target_map) != str(map_id) and normalize_map_id(target_map) != norm_mid:
                continue
            source_name = source.get("name", source.get("pn"))
            for target in visible:
                if target is source or target.get("name", target.get("pn")) != target_name:
                    continue
                a = self._portal_platform(source, nodes)
                b = self._portal_platform(target, nodes)
                if a is None or b is None or a.id == b.id:
                    continue
                key = (source_name, target_name, a.id, b.id)
                if key in seen:
                    continue
                seen.add(key)
                tx = float(target["x"])
                sx = float(source["x"])
                if abs(tx - sx) > self.teleport_distance_px:
                    # 04 §3.2：同图门距离超过阈值时是「走过去」而不是「瞬移捷径」，
                    # 强行连边会让寻路把整段路程压缩成 0 代价。
                    continue
                edges.append(PlatformEdge(
                    from_id=a.id, to_id=b.id, action=ACT_PORTAL, cost=PORTAL_COST,
                    trigger_x=sx, trigger_x_range=(sx, sx), takeoff_x=sx,
                    landing_x=tx, landing_x_range=(tx, tx),
                    target_y=b.surface_y_at(tx), confidence=1.0,
                    portal_name=str(source_name), target_portal_name=str(target_name),
                    description=(f"同图传送 {source_name}->{target_name} "
                                 f"P{a.id}->P{b.id}")))
        return edges

    def _build_edges(self, nodes: List[PlatformNode],
                     ladders: List[LadderRopeNode]) -> List[PlatformEdge]:
        edges: List[PlatformEdge] = []
        walk_sides: Dict[int, set] = defaultdict(set)
        walk_pairs: Dict[Tuple[int, int], int] = {}
        for a in nodes:
            for b in nodes:
                if a.id == b.id:
                    continue
                side = self._walk_touch_side(a, b)
                if side is not None:
                    walk_sides[a.id].add(side)
                    walk_pairs[(a.id, b.id)] = side
        for a in nodes:
            for b in nodes:
                if a.id == b.id:
                    continue
                # 平台端头与斜坡端点首尾相接 → 直接走过去，不建跳/下跳边
                walk_side = walk_pairs.get((a.id, b.id))
                if walk_side is not None:
                    edges.append(self._walk_edge(a, b, walk_side))
                    continue
                dy = a.y - b.y            # >0 表示 b 在 a 上方
                if b.x_min >= a.x_max - 20 and b.x_min - a.x_max <= self.max_jump_dx:
                    edge = self._side_jump_edge(a, b, nodes, 1)
                    if edge is not None:
                        edges.append(edge)
                elif b.x_max <= a.x_min + 20 and a.x_min - b.x_max <= self.max_jump_dx:
                    edge = self._side_jump_edge(a, b, nodes, -1)
                    if edge is not None:
                        edges.append(edge)

                # 上跳：x 深度重叠(>=21) 且 b 在 a 上方。
                ox = min(a.x_max, b.x_max) - max(a.x_min, b.x_min)
                if ox >= 21 and 15 < dy <= self.max_jump_up:
                    xs = max(a.x_min, b.x_min) + 5
                    xe = min(a.x_max, b.x_max) - 5
                    if xe - xs >= 20:
                        # 上跳同样做中间层射线遮挡校验（与下跳 _blocked 口径一致）：
                        # 起跳窗口内被第三方平台挡住的 x 段挖除，最长剩余段 ≥20px
                        # 才建边，否则跳起会撞头、动作白失败一次。
                        span = self._up_jump_clear_span(
                            xs, xe, a.y, b.y, nodes, a.id, b.id,
                            bottom_node=a, top_node=b)
                        if span is not None:
                            xs, xe = span
                            mid_x = (xs + xe) / 2.0
                            edges.append(PlatformEdge(
                                from_id=a.id, to_id=b.id, action=ACT_JUMP_UP,
                                cost=JUMP_UP_BASE_COST + dy / 400.0,
                                trigger_x_range=(xs, xe),
                                landing_x=mid_x,
                                target_y=b.surface_y_at(mid_x),
                                description=(f"上跳 P{a.id}->P{b.id} dy={dy:.0f} "
                                             f"窗口[{xs:.0f},{xe:.0f}]")))

                ddy = b.y - a.y
                if not a.forbid_fall_down and DOWN_JUMP_MIN_DY <= ddy <= DOWN_JUMP_MAX_DY:
                    overlap_lo = max(a.x_min, b.x_min)
                    overlap_hi = min(a.x_max, b.x_max)
                    if overlap_hi - overlap_lo >= DOWN_JUMP_MIN_OVERLAP:
                        xs = overlap_lo + SAFE_MARGIN
                        xe = overlap_hi - SAFE_MARGIN
                        clear = self._up_jump_clear_span(
                            xs, xe, b.y, a.y, nodes, a.id, b.id,
                            src_node=a, check_forbid_fall_down=True,
                            bottom_node=b, top_node=a)
                        if clear is not None:
                            cxs, cxe = clear
                            center = 0.5 * (b.x_min + b.x_max)
                            trigger_x = (center if cxs <= center <= cxe
                                         else 0.5 * (cxs + cxe))
                            edges.append(PlatformEdge(
                                from_id=a.id, to_id=b.id, action=ACT_DOWN_JUMP,
                                cost=DOWN_JUMP_BASE_COST + natural_fall_time(ddy),
                                trigger_x=trigger_x,
                                trigger_x_range=(cxs, cxe), landing_x=trigger_x,
                                target_y=b.surface_y_at(trigger_x),
                                description=(f"下跳 P{a.id}->P{b.id} dy={ddy:.0f} "
                                             f"窗口[{cxs:.0f},{cxe:.0f}]")))
                for direction in (1, -1):
                    if direction in walk_sides[a.id]:
                        continue
                    edge = self._natural_drop_edge(a, b, nodes, direction)
                    if edge is not None:
                        edges.append(edge)

        for ld in ladders:
            bid, tid = ld.bottom_platform_id, ld.top_platform_id
            if bid and tid and bid != tid:
                edges.append(PlatformEdge(
                    from_id=bid, to_id=tid, action=ACT_CLIMB_UP,
                    cost=CLIMB_UP_BASE_COST + ld.length / 80.0, trigger_x=float(ld.x),
                    ladder_id=ld.id, is_rope=not ld.is_ladder, target_y=ld.y1,
                    description=f"爬梯上 L{ld.id} P{bid}->P{tid} x={ld.x}"))
                edges.append(PlatformEdge(
                    from_id=tid, to_id=bid, action=ACT_CLIMB_DOWN,
                    cost=CLIMB_DOWN_BASE_COST + ld.length / 100.0, trigger_x=float(ld.x),
                    ladder_id=ld.id, is_rope=not ld.is_ladder, target_y=ld.y2,
                    description=f"爬梯下 L{ld.id} P{tid}->P{bid} x={ld.x}"))
            for nd in nodes:
                edge = self._jump_grab_edge(nd, ld, nodes)
                if edge is not None:
                    edges.append(edge)
        edges.extend(self._rope_jump_edges(ladders))
        return edges

    def _blocked(self, x: float, y_top: float, y_bottom: float,
                 nodes: List[PlatformNode], src_id: int, tgt_id: int) -> bool:
        """射线遮挡：y_top~y_bottom 之间该 x 处是否有第三方平台表面。"""
        for nd in nodes:
            if nd.id in (src_id, tgt_id):
                continue
            if not nd.contains_x(x):
                continue
            sy = nd.surface_y_at(x)
            if y_top + 5 < sy < y_bottom - 5:
                return True
        return False

    def _up_jump_clear_span(self, xs: float, xe: float, y_bottom: float,
                            y_top: float, nodes: List[PlatformNode],
                            src_id: int, tgt_id: int,
                            src_node: Optional[PlatformNode] = None,
                            check_forbid_fall_down: bool = False,
                            bottom_node: Optional[PlatformNode] = None,
                            top_node: Optional[PlatformNode] = None):
        """上/下跳窗口 [xs, xe] 内挖除被中间层平台遮挡（或 forbidFallDown）的 x，返回最长连续剩余段。

        y_top/y_bottom 语义与 _blocked 一致（y 值小 = 高）：y_top=b.y（目标面）、
        y_bottom=a.y（源面）。逐点采样复用 _blocked；最长剩余段不足 20px 时
        返回 None（整条边不建）。
        """
        try:
            lo, hi = float(xs), float(xe)
        except (TypeError, ValueError):
            return None
        if hi - lo < 20.0:
            return None
        step = 4.0
        n = max(1, int(math.ceil((hi - lo) / step)))
        best_lo = best_hi = None
        best_len = 0.0
        run_lo = run_hi = None
        for i in range(n + 1):
            x = lo + (hi - lo) * i / n
            yt = top_node.surface_y_at(x) if top_node is not None else y_top
            yb = bottom_node.surface_y_at(x) if bottom_node is not None else y_bottom
            blocked = self._blocked(x, yt, yb, nodes, src_id, tgt_id)
            if not blocked and check_forbid_fall_down and src_node is not None:
                blocked = src_node.forbids_fall_down_at(x)
            if blocked:
                run_lo = run_hi = None
                continue
            if run_lo is None:
                run_lo = run_hi = x
            else:
                run_hi = x
            if run_lo is not None and run_hi - run_lo > best_len:
                best_len, best_lo, best_hi = run_hi - run_lo, run_lo, run_hi
        if best_lo is None or best_len < 20.0:
            return None
        return (best_lo, best_hi)


@dataclass
class WorldPortalEdge:
    source_map_id: str
    target_map_id: str
    source_portal: dict
    source_platform_id: Optional[int] = None


class WorldRoutePlanner:
    """04 §6：仅可见 type/pt=2 跨图门组成有向图，Dijkstra 求最少跳数。"""

    def __init__(self):
        self._out: Dict[str, List[WorldPortalEdge]] = defaultdict(list)

    def add_edge(self, source_map, target_map, source_portal: dict,
                 source_platform_id: Optional[int] = None) -> Optional[WorldPortalEdge]:
        if PlatformGraphBuilder._portal_type(source_portal) != 2:
            return None
        source_id = normalize_map_id(source_map)
        target_id = normalize_map_id(target_map)
        if not source_id or not target_id or target_id == "999999999":
            return None
        if source_id == target_id:
            return None
        edge = WorldPortalEdge(source_id, target_id, dict(source_portal),
                               source_platform_id)
        self._out[source_id].append(edge)
        return edge

    def add_graph(self, graph: PlatformGraph) -> None:
        for portal in graph.portals:
            target_map = portal.get("toMap", portal.get("tm"))
            if target_map in (None, 999999999, "999999999", ""):
                continue
            node = None
            try:
                node = graph.node_at(float(portal["x"]), float(portal["y"]))
            except (KeyError, TypeError, ValueError):
                pass
            self.add_edge(graph.map_id, target_map, portal,
                          node.id if node is not None else None)

    def find_path(self, start_map, target_map) -> Optional[List[WorldPortalEdge]]:
        start = normalize_map_id(start_map)
        target = normalize_map_id(target_map)
        if not start or not target or target == "999999999":
            return None
        if start == target:
            return []
        open_set = [(0, 0, start, [])]
        best = {start: 0}
        sequence = 0
        while open_set:
            hops, _seq, map_id, path = heapq.heappop(open_set)
            if hops != best.get(map_id):
                continue
            if map_id == target:
                return path
            for edge in self._out.get(map_id, ()):
                next_hops = hops + 1
                if next_hops >= best.get(edge.target_map_id, sys.maxsize):
                    continue
                best[edge.target_map_id] = next_hops
                sequence += 1
                heapq.heappush(open_set, (next_hops, sequence,
                                          edge.target_map_id, path + [edge]))
        return None


# ---- 04 §6.1：version 2 拓扑落盘缓存 ----
_TOPOLOGY_MEMORY = {}


def _reject_json_constant(const: str):
    raise ValueError(f"非法 JSON 浮点常量: {const}")


def _read_json_file(path):
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh, parse_constant=_reject_json_constant)
    except (OSError, TypeError, ValueError):
        return None


def _file_signature(path):
    if not path:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return {"path": os.path.abspath(path), "mtime_ns": stat.st_mtime_ns,
            "size": stat.st_size}


# 建图规则版本：改边生成规则（如斜坡连续面改走不跳）时 +1，旧缓存自动失效重建
# 4（2026-12-17 #37）：上升侧跳加「过沿高度」约束；回滚 #34 误删的 gap=0 上升边
# 5（2026-12-20）：合并节点 y 取 raw_lines 竖直中点；104030001 两条连续斜坡合并
# 6（2026-12-30）：实机耗时秒数标定边权 + sakaliliqu/map 双格式(foothold/ladderRope/portal/life.mobs/forbidFallDown) + 位置感知 Dijkstra
# 7（2026-12-30）：Boss mobTime 中位数截断 + 严格字符串布尔解析(_as_bool) + 9位/5位 map_id 缓存一致性修复
# 8（2026-12-31）：梯绳底端绑定改非对称阈值 [-5, +35]，悬空超过 5px 不再直连 CLIMB_UP，改由 JUMP_GRAB 建边
# 9（2027-01-02）：自然走落拆出 WALK_DROP_MIN_DY=12，小落差桥/台阶（如 101030101 P20→P25/P26 dy=25）正常生成 WALK_*_DROP 边
TOPOLOGY_RULES_VERSION = 9


def topology_source_signature(map_path, calibration_path=None, wz_signature=None,
                              merge_pairs=None) -> dict:
    sig = {"map": _file_signature(map_path),
           "minimap_x_calibrations": _file_signature(calibration_path),
           "wz": wz_signature,
           "rules": TOPOLOGY_RULES_VERSION}
    if merge_pairs:
        # 合并规则变化必须让旧缓存失效（旧缓存的 signature 里没有这个键）
        sig["platform_merge_pairs"] = [list(p) for p in merge_pairs]
    return sig


def topology_cache_path(cache_dir, map_id, merge_short_platforms=False,
                        enable_teleport=True) -> str:
    safe_id = "".join(c if c.isalnum() or c in ("-", "_") else "_"
                      for c in str(map_id))
    mode = "merged" if merge_short_platforms else "raw"
    return os.path.join(cache_dir,
                        f"{safe_id}_{mode}_tp{1 if enable_teleport else 0}.json")


def atomic_write_json(path, payload) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".topology_", suffix=".tmp",
                               dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def cache_is_current(payload, map_id, merge_short_platforms, signature,
                     enable_teleport=True,
                     teleport_distance_px=TELEPORT_DISTANCE_PX) -> bool:
    if not isinstance(payload, dict) or payload.get("cache_version") != 2:
        return False
    graph = payload.get("graph")
    if not isinstance(graph, dict) or graph.get("cache_schema") != 2:
        return False
    try:
        cached_tp = float(graph.get("teleport_distance_px", TELEPORT_DISTANCE_PX))
        want_tp = float(teleport_distance_px)
    except (TypeError, ValueError):
        return False
    return bool(
        _same_map_id(payload.get("map_id"), map_id)
        and bool(payload.get("merge_short_platforms")) == bool(merge_short_platforms)
        and bool(payload.get("enable_teleport")) == bool(enable_teleport)
        and cached_tp == want_tp
        and _same_map_id(graph.get("map_id"), map_id)
        and graph.get("source_signature") == signature
        and payload.get("source_signature") == signature
    )


def load_or_build_topology(map_id, map_path, cache_dir,
                           merge_short_platforms=False, enable_teleport=True,
                           calibration_path=None, wz_signature=None,
                           teleport_distance_px=TELEPORT_DISTANCE_PX) -> PlatformGraph:
    """内存→version 2 落盘→重建；任一依赖/模式变化即失效。"""
    mid = str(map_id)
    merge_pairs = (PLATFORM_MERGE_PAIRS.get(mid)
                   or PLATFORM_MERGE_PAIRS.get(normalize_map_id(mid)))
    signature = topology_source_signature(
        map_path, calibration_path, wz_signature,
        merge_pairs=merge_pairs)
    key = (mid, bool(merge_short_platforms), bool(enable_teleport),
           float(teleport_distance_px))
    memory_hit = _TOPOLOGY_MEMORY.get(key)
    if memory_hit is not None and memory_hit[0] == signature:
        return memory_hit[1]

    path = topology_cache_path(cache_dir, mid, merge_short_platforms, enable_teleport)
    payload = _read_json_file(path)
    graph = None
    if cache_is_current(payload, mid, merge_short_platforms, signature,
                        enable_teleport, teleport_distance_px):
        try:
            graph = PlatformGraph.from_cache_dict(payload["graph"])
        except (KeyError, TypeError, ValueError):
            graph = None
    if graph is None:
        data = _read_json_file(map_path)
        if not isinstance(data, dict):
            raise ValueError(f"无法读取地图数据: {map_path}")
        data.setdefault("map_id", mid)
        graph = PlatformGraphBuilder(
            enable_teleport=enable_teleport,
            teleport_distance_px=teleport_distance_px,
            merge_short_platforms=bool(merge_short_platforms)).build(data)
        graph.map_id = mid
        calibrations = _read_json_file(calibration_path) if calibration_path else None
        graph_dict = graph.to_cache_dict(
            data, merge_short_platforms, enable_teleport, signature, calibrations,
            teleport_distance_px=teleport_distance_px)
        outer = {"cache_version": 2, "map_id": mid,
                 "merge_short_platforms": bool(merge_short_platforms),
                 "enable_teleport": bool(enable_teleport),
                 "source_signature": signature, "graph": graph_dict}
        try:
            atomic_write_json(path, outer)
        except (OSError, TypeError, ValueError):
            pass                         # 缓存不可写不影响重新构图
    _TOPOLOGY_MEMORY[key] = (signature, graph)
    return graph


class WaypointManager:
    """04 §7：|dx|≥80 或 |dy|≥40 或动作非 WALK 时记录。"""

    def __init__(self, map_id, x_step=80.0, y_step=40.0):
        self.map_id = str(map_id)
        self.x_step = max(0.0, float(x_step))
        self.y_step = max(0.0, float(y_step))
        self.waypoints = []

    def record(self, x, y, action="WALK", **metadata) -> bool:
        x, y, action = float(x), float(y), str(action or "WALK").upper()
        last = self.waypoints[-1] if self.waypoints else None
        should_record = (last is None or action != "WALK"
                         or abs(x - last["x"]) >= self.x_step
                         or abs(y - last["y"]) >= self.y_step)
        if not should_record:
            return False
        point = {"x": x, "y": y, "action": action}
        point.update(metadata)
        self.waypoints.append(point)
        return True

    def mark(self, action, x=None, y=None, **metadata) -> bool:
        if (x is None or y is None) and not self.waypoints:
            raise ValueError("首个航点必须显式提供坐标")
        last = self.waypoints[-1] if self.waypoints else None
        return self.record(last["x"] if x is None else x,
                           last["y"] if y is None else y, action, **metadata)

    def to_dict(self) -> dict:
        return {"map_id": self.map_id, "sample_x_px": self.x_step,
                "sample_y_px": self.y_step, "waypoints": list(self.waypoints)}

    def save(self, directory) -> str:
        path = os.path.join(directory, f"route_map_{self.map_id}.json")
        atomic_write_json(path, self.to_dict())
        return path


# ---------------- 离线自测 ----------------
def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _synthetic_map(platforms, ladders=(), portals=()) -> dict:
    return {
        "map_id": "synthetic",
        "footholds": [
            {"x1": p[0], "y1": p[2], "x2": p[1], "y2": p[2]}
            for p in platforms],
        "ladders": list(ladders),
        "portals": list(portals),
    }


def _build_with_ids(platforms, ladders=(), portals=()):
    graph = PlatformGraphBuilder().build(_synthetic_map(platforms, ladders, portals))
    ids = []
    for x1, x2, y in platforms:
        nd = graph.node_at(0.5 * (x1 + x2), y, y_tol=1)
        _expect(nd is not None, f"合成平台未找到: {(x1, x2, y)}")
        ids.append(nd.id)
    return graph, ids


def _find_edge(graph: PlatformGraph, from_id: int, to_id: int, action: str):
    return next((e for e in graph.edges
                 if e.from_id == from_id and e.to_id == to_id and e.action == action), None)


def _run_synthetic_tests() -> None:
    # 下跳：35/320 边界、50px 原始重叠、10px 收缩和中间层遮挡。
    for drop, valid in ((34, False), (35, True), (320, True), (321, False)):
        g, (a, b) = _build_with_ids([(0, 200, 0), (0, 200, drop)])
        edge = _find_edge(g, a, b, ACT_DOWN_JUMP)
        _expect((edge is not None) == valid, f"下跳高差边界错误: {drop}")
        if drop == 35:
            _expect(math.isclose(edge.cost, DOWN_JUMP_BASE_COST + natural_fall_time(35)),
                    "下跳 cost 未按实机秒数标定")
            _expect(edge.trigger_x_range == (10, 190), "下跳触发区未两端收 10")
    g, (a, b) = _build_with_ids([(0, 100, 0), (50, 200, 100)])
    _expect(_find_edge(g, a, b, ACT_DOWN_JUMP) is not None, "50px 重叠应允许下跳")
    g, (a, b) = _build_with_ids([(0, 100, 0), (51, 200, 100)])
    _expect(_find_edge(g, a, b, ACT_DOWN_JUMP) is None, "49px 重叠不应允许下跳")
    g, (a, mid, b) = _build_with_ids([(0, 200, 0), (0, 200, 100), (0, 200, 200)])
    _expect(_find_edge(g, a, b, ACT_DOWN_JUMP) is None, "中间平台必须截断深层下跳")
    _expect(_find_edge(g, a, mid, ACT_DOWN_JUMP) is not None, "近层下跳必须保留")

    # 普通跳：raw 门控、confidence、下降支中间平台截获。
    g, (a, b) = _build_with_ids([(0, 100, 0), (140, 240, 0)])
    jump = _find_edge(g, a, b, ACT_JUMP_RIGHT)
    _expect(jump is not None and jump.confidence is not None, "普通右跳或 confidence 缺失")
    _expect(jump.takeoff_x == 90 and math.isclose(jump.landing_x, 152.5),
            "右跳未按 raw foothold 门控/抛物线求落点")
    _expect(0.0 <= jump.confidence <= 1.0, "confidence 必须归一化")
    g, (a, b, _mid) = _build_with_ids([(0, 100, 0), (140, 240, 0), (135, 160, -20)])
    _expect(_find_edge(g, a, b, ACT_JUMP_RIGHT) is None, "下降支被中间平台截获仍生成跳跃")

    # 自然下落与 dy>300 且走边被挡时的长落差跳。
    g, (a, b) = _build_with_ids([(0, 100, 0), (120, 240, 200)])
    walk = _find_edge(g, a, b, ACT_WALK_RIGHT_DROP)
    _expect(walk is not None and math.isclose(walk.cost, WALK_DROP_BASE_COST + natural_fall_time(200)),
            "自然下走或 cost 错误")
    _expect(math.isclose(natural_fall_time(100), math.sqrt(0.1)),
            "自然下落加速段时间公式错误")
    _expect(natural_fall_time(1000) > natural_fall_time(200), "终端速度段单调性错误")
    g, (a, _mid, b) = _build_with_ids(
        [(0, 100, 0), (100, 110, 200), (104, 240, 400)])
    _expect(_find_edge(g, a, b, ACT_WALK_RIGHT_DROP) is None, "被挡自然下走不应生成")
    long_drop = _find_edge(g, a, b, ACT_JUMP_RIGHT_LONG_DROP)
    _expect(long_drop is not None, "深层遮挡后未生成可绕开的长落差跳")

    # 同图 type/pt=2 成对传送；跨图门只保留原始数据，不生成同图边。
    # 门距按 04 §3.2 的 teleport_distance_px=150 门控，因此这里取 130px 间距。
    portals = [
        {"x": 50, "y": 0, "pn": "a", "pt": 2, "tm": "synthetic", "tn": "b"},
        {"x": 160, "y": 0, "pn": "b", "pt": 2, "tm": "synthetic", "tn": "a"},
        {"x": 60, "y": 0, "pn": "out", "pt": 2, "tm": 40000, "tn": "sp"},
    ]
    g, (a, b) = _build_with_ids([(0, 100, 0), (140, 300, 0)], portals=portals)
    p_ab = _find_edge(g, a, b, ACT_PORTAL)
    p_ba = _find_edge(g, b, a, ACT_PORTAL)
    _expect(p_ab is not None and p_ba is not None, "同图双向成对传送边缺失")
    _expect(math.isclose(p_ab.cost, PORTAL_COST) and PORTAL_COST > 0.0,
            "同图传送 cost 应使用标定秒数")
    _expect(len(g.portals) == 3 and len([e for e in g.edges if e.action == ACT_PORTAL]) == 2,
            "原始 portal 保留或跨图过滤错误")

    # 同图传送距离门控（04 §3.2）：超过 teleport_distance_px 的同图门不连捷径。
    far_portals = [
        {"x": 50, "y": 0, "pn": "a", "pt": 2, "tm": "synthetic", "tn": "b"},
        {"x": 900, "y": 0, "pn": "b", "pt": 2, "tm": "synthetic", "tn": "a"},
    ]
    g, (a, b) = _build_with_ids([(0, 300, 0), (600, 1000, 0)], portals=far_portals)
    _expect(not [e for e in g.edges if e.action == ACT_PORTAL],
            "远距离同图门不应合并成 0 代价捷径")
    near_portals = [
        {"x": 50, "y": 0, "pn": "a", "pt": 2, "tm": "synthetic", "tn": "b"},
        {"x": 190, "y": 0, "pn": "b", "pt": 2, "tm": "synthetic", "tn": "a"},
    ]
    g, (a, b) = _build_with_ids([(0, 120, 0), (160, 300, 0)], portals=near_portals)
    _expect(len([e for e in g.edges if e.action == ACT_PORTAL]) == 2,
            "150px 内同图门应保留双向捷径")

    # 闭环巡逻编排（04 §5.2）：按勾选顺序两两 A*，最后一段回到起点。
    g, (a, b) = _build_with_ids([(0, 100, 0), (140, 240, 0)])
    route = g.build_patrol_route([a, b])
    _expect(route["ok"] and route["platforms"] == [a, b], "闭环巡逻顺序或 ok 标志错误")
    _expect(len(route["segments"]) == 2
            and all(s["reachable"] for s in route["segments"]),
            "闭环巡逻应包含 A→B 与 B→A 两段且均可达")
    _expect(bool(route["edges"]) and route["edges"][0].from_id == a,
            "闭环巡逻边链未从首个平台开始拼接")
    dup = g.build_patrol_route([a, a, 999])
    _expect(dup["platforms"] == [a] and dup["missing"] == [999] and not dup["ok"],
            "重复平台未去重或未知平台未登记")
    g2, (top, mid, bot) = _build_with_ids([(0, 200, 0), (0, 200, 100), (0, 200, 200)])
    broken = g2.build_patrol_route([top, bot, mid])
    _expect(not broken["ok"] and any(not s["reachable"] for s in broken["segments"]),
            "不可逆闭环（下跳单向）应标记不可达")

    # 单绳跳抓：x(t)=125t，y(t) 必须命中绳高窗，目标为绳顶平台。
    g, (a, top) = _build_with_ids(
        [(0, 100, 100), (130, 220, -120)],
        ladders=[{"x": 150, "y1": -100, "y2": 80, "l": 0}])
    grab = _find_edge(g, a, top, ACT_JUMP_GRAB)
    _expect(grab is not None and grab.ladder_id == 1 and grab.target_ladder_id == 1,
            "单绳跳抓边或梯绳字段缺失")
    t = float(grab.grab_t)
    _expect(t <= JUMP_GRAB_MAX_AIR_S
            and math.isclose(jump_y_at(grab.takeoff_y, t), grab.target_y, abs_tol=0.5),
            "单绳跳抓 takeoff/target 运动学不一致（应走分段加速模型）")
    _expect(grab.rope_y_top is not None and grab.rope_y_bot is not None
            and grab.rope_y_top <= grab.target_y <= grab.rope_y_bot,
            "跳抓边未写入绳界或抓点不在绳界内")
    _expect(-100 <= grab.target_y <= 80, "抓点不在绳高度窗")

    # 双绳侧跳：两绳高度窗交集求 takeoff_y，并保留目标绳 ID。
    g, (src_top, dst_top) = _build_with_ids(
        [(50, 150, -120), (150, 250, -180)],
        ladders=[{"x": 100, "y1": -100, "y2": 0, "l": 0},
                 {"x": 150, "y1": -160, "y2": -40, "l": 0}])
    rope_jump = _find_edge(g, src_top, dst_top, ACT_ROPE_JUMP_RIGHT)
    _expect(rope_jump is not None, "双绳高度窗同时可达时应生成侧跳")
    _expect(rope_jump.ladder_id == 1 and rope_jump.target_ladder_id == 2,
            "双绳源/目标 ladder_id 错误")
    _expect(-98 <= rope_jump.takeoff_y <= 0, "双绳 takeoff_y 不在高度窗交集")
    _expect(-160 <= rope_jump.target_y <= -40, "双绳落点不在目标绳高度窗")

    # 字典序：同 cost 先少绳梯，再少 hop；失败惩罚仍参与总 cost。
    nodes = {i: PlatformNode(i, i * 100, i * 100 + 20, 0) for i in range(1, 5)}
    rope_route = PlatformGraph("tie", nodes, [], [
        PlatformEdge(1, 4, ACT_CLIMB_UP, 1.0, ladder_id=1),
        PlatformEdge(1, 2, ACT_JUMP_RIGHT, 0.5),
        PlatformEdge(2, 4, ACT_JUMP_RIGHT, 0.5),
    ])
    path = rope_route.find_path(1, 4)
    _expect(path is not None and [e.action for e in path] == [ACT_JUMP_RIGHT, ACT_JUMP_RIGHT],
            "同 cost 未优先少绳梯")
    hop_route = PlatformGraph("tie", nodes, [], [
        PlatformEdge(1, 4, ACT_PORTAL, 1.0),
        PlatformEdge(1, 2, ACT_JUMP_RIGHT, 0.5),
        PlatformEdge(2, 4, ACT_JUMP_RIGHT, 0.5),
    ])
    path = hop_route.find_path(1, 4)
    _expect(path is not None and len(path) == 1 and path[0].action == ACT_PORTAL,
            "同 cost/绳梯数未优先少 hop")
    penalized = hop_route.find_path(1, 4, lambda e: 50.0 if e.action == ACT_PORTAL else 0.0)
    _expect(penalized is not None and len(penalized) == 2, "edge_penalty_fn 未触发改路")

    # P6 跨图：隐藏 type=1 的 A->C 捷径不可用，只能经可见门 A->B->C。
    def world_graph(mid, portals):
        data = _synthetic_map([(0, 100, 0)], portals=portals)
        data["map_id"] = mid
        return PlatformGraphBuilder().build(data)

    ga = world_graph("A", [
        {"x": 50, "y": 0, "pn": "ab", "pt": 2, "tm": "B", "tn": "start"},
        {"x": 50, "y": 0, "pn": "ac_hidden", "pt": 1, "tm": "C", "tn": "start"},
        {"x": 50, "y": 0, "pn": "spawn", "pt": 0, "tm": "C", "tn": "start"},
        {"x": 50, "y": 0, "pn": "invalid", "pt": 2, "tm": 999999999, "tn": "start"},
    ])
    gb = world_graph("B", [
        {"x": 50, "y": 0, "pn": "bc", "type": 2, "toMap": "C", "toName": "start"}])
    gc = world_graph("C", [])
    world = WorldRoutePlanner()
    for graph in (ga, gb, gc):
        world.add_graph(graph)
    route = world.find_path("A", "C")
    _expect(route is not None and [e.target_map_id for e in route] == ["B", "C"],
            "WorldRoutePlanner 未按可见门求最少跳数")
    _expect(all(e.source_platform_id == 1 for e in route), "跨图门未记录源平台 ID")
    _expect(world.find_path("C", "A") is None, "传送门图必须是有向图")
    _expect(world.find_path("A", "A") == [], "同图宏观路径应为空序列")

    # P6 缓存：内外 version 2、重启恢复、源地图与标定签名失效、损坏重建。
    with tempfile.TemporaryDirectory() as tmp:
        map_path = os.path.join(tmp, "cache_map.json")
        calibration_path = os.path.join(tmp, "minimap_x_calibrations.json")
        cache_dir = os.path.join(tmp, "assets", "topology_cache")
        cache_data = _synthetic_map([(0, 100, 0)])
        cache_data["map_id"] = "cache"
        cache_data["minimap"] = {"width": 100, "height": 80}
        with open(map_path, "w", encoding="utf-8") as fh:
            json.dump(cache_data, fh)
        with open(calibration_path, "w", encoding="utf-8") as fh:
            json.dump({"samples": [[0, 0]]}, fh)
        kwargs = dict(cache_dir=cache_dir, calibration_path=calibration_path)
        first = load_or_build_topology("cache", map_path, **kwargs)
        cache_path = topology_cache_path(cache_dir, "cache", False, True)
        saved = _read_json_file(cache_path)
        _expect(saved["cache_version"] == saved["graph"]["cache_schema"] == 2,
                "拓扑缓存内外版本必须为 2")
        _expect(saved["graph"]["miniMap"] == cache_data["minimap"]
                and saved["graph"]["footholds"] and saved["graph"]["calibrations"],
                "缓存未保存小地图/foothold/标定样本")
        _expect(load_or_build_topology("cache", map_path, **kwargs) is first,
                "同签名内存缓存未命中")
        _TOPOLOGY_MEMORY.clear()
        cache_mtime = os.stat(cache_path).st_mtime_ns
        restored = load_or_build_topology("cache", map_path, **kwargs)
        _expect(restored.stats() == first.stats()
                and os.stat(cache_path).st_mtime_ns == cache_mtime,
                "有效落盘缓存未直接恢复")
        cache_data["footholds"].append({"x1": 150, "y1": 0, "x2": 250, "y2": 0})
        with open(map_path, "w", encoding="utf-8") as fh:
            json.dump(cache_data, fh)
        _TOPOLOGY_MEMORY.clear()
        rebuilt = load_or_build_topology("cache", map_path, **kwargs)
        _expect(len(rebuilt.nodes) == 2, "地图源签名变化未触发重建")
        old_graph = rebuilt
        stat = os.stat(calibration_path)
        os.utime(calibration_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000))
        _TOPOLOGY_MEMORY.clear()
        rebuilt = load_or_build_topology("cache", map_path, **kwargs)
        _expect(rebuilt is not old_graph, "标定文件签名变化未触发重建")
        _TOPOLOGY_MEMORY.clear()
        with open(cache_path, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        _expect(load_or_build_topology("cache", map_path, **kwargs).stats() == rebuilt.stats(),
                "损坏缓存未回退重建")
        _expect(not cache_is_current({"cache_version": 1}, "cache", False, {}),
                "旧版本缓存不得命中")

    # 平台显式合并对：40001 的 P1+P2（591..630 / 669..759，缝 39）并成 [591,759]，id 重新顺序编号。
    merge_graph = PlatformGraphBuilder().build({
        "map_id": "40001",
        "footholds": [
            {"x1": 591, "y1": -625, "x2": 630, "y2": -625},
            {"x1": 669, "y1": -625, "x2": 759, "y2": -625},
            {"x1": 800, "y1": -625, "x2": 900, "y2": -625},
        ],
        "ladders": [], "portals": []})
    _expect(len(merge_graph.nodes) == 2, "PLATFORM_MERGE_PAIRS 未生效")
    _expect(any(nd.x_min == 591 and nd.x_max == 759 for nd in merge_graph.nodes.values()),
            "P1+P2 合并后范围应为 [591,759]")
    _expect(sorted(nd.id for nd in merge_graph.nodes.values()) == [1, 2],
            "显式合并后平台 id 未重新顺序编号")
    _expect(any(abs(ln.get("x1", 0) - 630) < 0.5 and abs(ln.get("x2", 0) - 669) < 0.5
                for ln in next(nd for nd in merge_graph.nodes.values()
                               if nd.x_min == 591).raw_lines),
            "合并后缺口应补桥接线段（画布才连续显示）")
    _expect(topology_source_signature("a", None, None, merge_pairs=[(1, 2)])
            != topology_source_signature("a", None, None),
            "合并对未进入缓存签名")

    # 斜坡连续面：平台端头与斜坡端点首尾相接（同点同高）→ 建 WALK_* 直走边，不再建 JUMP_*。
    slope_graph = PlatformGraphBuilder().build({
        "map_id": "synthetic",
        "footholds": [
            {"x1": 0, "y1": 100, "x2": 100, "y2": 100},
            {"x1": 100, "y1": 100, "x2": 200, "y2": 0},
            {"x1": 200, "y1": 0, "x2": 400, "y2": 0},
        ],
        "ladders": [], "portals": []})
    _slope_nodes = {nd.x_min: nd for nd in slope_graph.nodes.values()}
    _sa, _sb, _sc = _slope_nodes[0], _slope_nodes[100], _slope_nodes[200]
    _expect(_find_edge(slope_graph, _sa.id, _sb.id, ACT_WALK_RIGHT) is not None,
            "平台端头接斜坡应建 WALK_RIGHT 直走边")
    _expect(_find_edge(slope_graph, _sb.id, _sc.id, ACT_WALK_RIGHT) is not None,
            "斜坡接平台应建 WALK_RIGHT 直走边")
    _expect(_find_edge(slope_graph, _sc.id, _sb.id, ACT_WALK_LEFT) is not None,
            "斜坡向左下应建 WALK_LEFT 直走边")
    _expect(_find_edge(slope_graph, _sa.id, _sb.id, ACT_JUMP_RIGHT) is None,
            "相接斜坡不应再建 JUMP_RIGHT")
    _we = _find_edge(slope_graph, _sa.id, _sb.id, ACT_WALK_RIGHT)
    _expect(_we is not None and abs(_we.landing_x - 150.0) < 1e-6
            and abs(_we.target_y - 50.0) < 1e-6,
            "WALK 边 landing/ target_y 应取目标节点中部表面插值")

    # P6 航点：80/40px 的 OR 条件、特殊动作强制记录与原子导出。
    with tempfile.TemporaryDirectory() as tmp:
        waypoints = WaypointManager("route")
        _expect(waypoints.record(0, 0), "首个航点必须记录")
        _expect(not waypoints.record(79, 39), "未达 80/40px 不应记录 WALK")
        _expect(waypoints.record(80, 39), "dx=80 必须记录")
        _expect(waypoints.record(80, 79), "dy=40 必须记录")
        _expect(waypoints.mark("DOWN_JUMP"), "特殊动作必须在原坐标强制记录")
        route_path = waypoints.save(tmp)
        exported = _read_json_file(route_path)
        _expect(len(exported["waypoints"]) == 4
                and exported["waypoints"][-1]["action"] == "DOWN_JUMP",
                "航点导出或动作标记错误")

    # 双格式（sakaliliqu/map）：foothold/ladderRope/portal/life.mobs/forbidFallDown 与缓存往返。
    new_schema = {
        "id": "000099999",
        "info": {"mobRate": 1.5},
        "miniMap": {"width": 1000, "height": 600, "centerX": 500, "centerY": 300, "mag": 4},
        "foothold": [
            {"id": 10, "x1": 0, "y1": 0, "x2": 300, "y2": 0, "forbidFallDown": True},
            {"id": 11, "x1": 0, "y1": 100, "x2": 300, "y2": 100, "forbidFallDown": False},
            {"id": 12, "x1": 0, "y1": 200, "x2": 300, "y2": 200, "forbidFallDown": False},
            {"id": 13, "x1": 0, "y1": 0, "x2": 0, "y2": 200, "is_wall": True},
        ],
        "ladderRope": [
            {"id": 1, "x": 150, "y1": 0, "y2": 100, "l": 1, "kind": "ladder"},
        ],
        "portal": [
            {"pn": "a", "pt": 2, "x": 50, "y": 100, "tm": 99999, "tn": "b"},
            {"pn": "b", "pt": 2, "x": 120, "y": 200, "tm": 99999, "tn": "a"},
        ],
        "life": {
            "mobs": [
                {"id": "100100", "x": 80, "y": 95, "cy": 100, "fh": 11, "rx0": 20, "rx1": 240, "mobTime": 0, "hide": 0},
                {"id": "100100", "x": 200, "y": 95, "cy": 100, "fh": 11, "rx0": 50, "rx1": 260, "mobTime": 0, "hide": 0},
                {"id": "100101", "x": 100, "y": 195, "cy": 200, "fh": 12, "rx0": 10, "rx1": 290, "mobTime": 10, "hide": 1},
            ],
            "npcs": [],
        },
    }
    ns_g = PlatformGraphBuilder().build(new_schema)
    _expect(ns_g.has_life_data and len(ns_g.nodes) == 3, "sakaliliqu/map 双格式解析失败")
    top_n = ns_g.node_at(150, 0, y_tol=5)
    mid_n = ns_g.node_at(150, 100, y_tol=5)
    bot_n = ns_g.node_at(150, 200, y_tol=5)
    _expect(top_n is not None and mid_n is not None and bot_n is not None, "新格式节点定位失败")
    _expect(top_n.forbid_fall_down and _find_edge(ns_g, top_n.id, mid_n.id, ACT_DOWN_JUMP) is None,
            "forbidFallDown 平台不得生成 DOWN_JUMP 边")
    _expect(_find_edge(ns_g, mid_n.id, bot_n.id, ACT_DOWN_JUMP) is not None,
            "允许下跳的中间平台应生成 DOWN_JUMP")
    _expect(mid_n.spawn_count == 2 and len(mid_n.spawn_points) == 2
            and bot_n.spawn_count == 0 and top_n.spawn_count == 0,
            "life.mobs 应按 fh 精确绑定并跳过 hide=1 怪")
    _expect(_find_edge(ns_g, mid_n.id, bot_n.id, ACT_PORTAL) is not None,
            "9位 map_id='000040001' 应匹配整数 tm=40001 的同图传送门")
    ns_rt = PlatformGraph.from_cache_dict(ns_g.to_cache_dict(new_schema))
    _expect(ns_rt.has_life_data and ns_rt.nodes[mid_n.id].spawn_count == 2
            and ns_rt.nodes[top_n.id].forbid_fall_down,
            "新字段缓存往返丢失")

    # 位置感知 Dijkstra：长平台左右两侧有两条绳梯，从左端出发必须选左绳、从右端出发选右绳。
    pg_nodes = {
        1: PlatformNode(1, 0, 1000, 200),
        2: PlatformNode(2, 0, 1000, 0),
    }
    pg_edges = [
        PlatformEdge(1, 2, ACT_CLIMB_UP, cost=4.0, trigger_x=100.0, landing_x=100.0, ladder_id=1),
        PlatformEdge(1, 2, ACT_CLIMB_UP, cost=4.0, trigger_x=900.0, landing_x=900.0, ladder_id=2),
        PlatformEdge(2, 1, ACT_DOWN_JUMP, cost=1.1, trigger_x=500.0, trigger_x_range=(20.0, 980.0)),
    ]
    pg = PlatformGraph("pos_aware", pg_nodes, [], pg_edges)
    p_left = pg.find_path(1, 2, start_x=120.0)
    p_right = pg.find_path(1, 2, start_x=880.0)
    _expect(p_left and p_left[0].ladder_id == 1 and p_right and p_right[0].ladder_id == 2,
            "位置感知 Dijkstra 未按当前位置选就近绳梯")
    sp_down = pg.shortest_paths_from(2, start_x=100.0)
    _expect(1 in sp_down and sp_down[1][0] < 1.3 and abs(sp_down[1][1] - 100.0) < 1e-3,
            "DOWN_JUMP 范围夹紧未免去走到平台中心的耗时")

    # TSP 巡逻环：4 点直线布局 A-B-C-D，输出应避免来回折返。
    tsp_nodes = {i: PlatformNode(i, i * 200, i * 200 + 100, 0) for i in range(1, 5)}
    tsp_edges = []
    for i in range(1, 5):
        for j in range(1, 5):
            if i != j:
                tsp_edges.append(PlatformEdge(
                    i, j, ACT_JUMP_RIGHT if j > i else ACT_JUMP_LEFT,
                    cost=abs(j - i) * 2.0,
                    takeoff_x=tsp_nodes[i].x_max if j > i else tsp_nodes[i].x_min,
                    landing_x=tsp_nodes[j].x_min if j > i else tsp_nodes[j].x_max))
    tsp_g = PlatformGraph("tsp", tsp_nodes, [], tsp_edges)
    order = tsp_g.build_tsp_patrol_order([1, 4, 2, 3], start_pid=1)
    _expect(order[0] == 1 and set(order) == {1, 2, 3, 4} and order in ([1, 2, 3, 4], [1, 4, 3, 2]),
            f"TSP 巡逻环未消除交叉折返: {order}")

    print("[self-test] 下跳/遮挡/跳跃/下落/传送/跳抓/双绳/A*/位置感知/TSP/双格式/跨图/缓存/航点合成断言全绿")


def _check_30000(graph: PlatformGraph) -> None:
    """30000 三条悬空绳：校验分段加速模型自洽 + 抓点落在绳界内（方案-1）。"""
    expected = {
        (14, 12, 2): (95.0,),
        (6, 1, 3): (-325.0,),
        (9, 3, 4): (-145.0,),
    }
    for (from_id, to_id, ladder_id), (takeoff_y,) in expected.items():
        edge = _find_edge(graph, from_id, to_id, ACT_JUMP_GRAB)
        _expect(edge is not None and edge.ladder_id == ladder_id,
                f"30000 缺跳抓 P{from_id}->L{ladder_id}->P{to_id}")
        ld = graph.ladders[ladder_id - 1]
        t = (float(edge.grab_t) if edge.takeoff_x is None
         else jump_time_for(ld.x - edge.takeoff_x))
        _expect(math.isclose(edge.takeoff_y, takeoff_y),
                f"30000 L{ladder_id} 起跳高度与源平台不符: {edge.description}")
        _expect(edge.grab_t is not None and math.isclose(edge.grab_t, t, abs_tol=1e-6)
                and t <= JUMP_GRAB_MAX_AIR_S,
                f"30000 L{ladder_id} 抓绳时刻不是分段模型反解: {edge.description}")
        _expect(math.isclose(jump_y_at(edge.takeoff_y, t), edge.target_y, abs_tol=1e-6),
                f"30000 L{ladder_id} 抓点 y 与弹道不自洽: {edge.description}")
        _expect(edge.rope_y_top is not None and edge.rope_y_bot is not None
                and edge.rope_y_top <= edge.target_y <= edge.rope_y_bot,
                f"30000 L{ladder_id} 抓点不在绳界 [y_top,y_bot] 内: {edge.description}")
        print(f"  跳抓 P{from_id}->L{ladder_id}->P{to_id}: t={t:.3f}s, "
              f"y={edge.target_y:.3f}, 绳界=[{edge.rope_y_top:.1f},{edge.rope_y_bot:.1f}]")
    _expect(len(graph.portals) == 4, "30000 原始 portals 未完整保留")
    _expect(not any(e.action == ACT_PORTAL for e in graph.edges),
            "30000 跨图门不应误生成同图 PORTAL")


def _demo(path: str) -> None:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    g = PlatformGraphBuilder().build(data)
    st = g.stats()
    print("=" * 60)
    print(f"map_id={g.map_id}  {st}")
    if g.map_id == "30000":
        _check_30000(g)
    print("-" * 60)
    for nd in sorted(g.nodes.values(), key=lambda n: (-n.y, n.x_min)):
        print(f"  P{nd.id:<3d} x[{nd.x_min:>5d},{nd.x_max:>5d}] "
              f"y={nd.y:>5d} len={nd.length:>4d} layer={nd.layer}")
    print("-" * 60)
    for ld in g.ladders:
        print(f"  L{ld.id} x={ld.x} y[{ld.y1},{ld.y2}] "
              f"{'梯' if ld.is_ladder else '绳'} "
              f"top=P{ld.top_platform_id} bot=P{ld.bottom_platform_id}")
    print("=" * 60)

    probes = [(685, 52), (-259.9, 165.6), (1146, 53)]
    for wx, wy in probes:
        nd = g.node_at(wx, wy)
        print(f"world=({wx},{wy}) -> {('P%d' % nd.id) if nd else 'None'}")
    start = g.node_at(1146, 53)
    goal = g.node_at(-259.9, 165.6)
    if start and goal:
        path = g.find_path(start.id, goal.id)
        print(f"\n路径 P{start.id} -> P{goal.id}:", "无解" if path is None else f"{len(path)} 步")
        if path:
            for k, e in enumerate(path, 1):
                print(f"  {k}. {e.action:<22s} P{e.from_id}->P{e.to_id} "
                      f"cost={e.cost:.2f} | {e.description}")


if __name__ == "__main__":
    _run_synthetic_tests()
    arg = sys.argv[1] if len(sys.argv) > 1 else r"E:\w11\XUEXI\mxdjson\data\maps\30000.json"
    if arg != "--self-test":
        _demo(arg)
