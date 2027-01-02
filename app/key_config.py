"""脚本按键 / 攻击范围配置（界面写入，脚本读取）。

主窗口把「攻击键、monster/jz 前缀、realme 类别名、四向攻击范围、4 个定时按键」
保存到程序目录下的 ``key_config.json``；脚本 demo_follow_me.py 启动时按
「exe 同目录 → 脚本目录及其上层」的顺序读取并覆盖自身默认值。文件缺失或损坏时
双方都退回内置默认值。
"""

from __future__ import annotations

import json
import math
import os
import threading
import time

from .paths import app_dir

KEY_CONFIG_NAME = "key_config.json"
_SAVE_LOCK = threading.Lock()


def _reject_json_constant(const: str):
    """P2-H10: 拒绝 JSON 中非标准 NaN / Infinity / -Infinity 常量。"""
    raise ValueError(f"非法 JSON 浮点常量: {const}")


def _finite_float(val, default: float, lo: float | None = None,
                  hi: float | None = None) -> float:
    """将 val 转为有限浮点并夹取到 [lo, hi]；NaN / Inf / 非法类型回退 default。"""
    try:
        v = float(val)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(v):
        return float(default)
    if lo is not None:
        v = max(float(lo), v)
    if hi is not None:
        v = min(float(hi), v)
    return v


def _finite_int(val, default: int, lo: int | None = None,
                hi: int | None = None) -> int:
    """将 val 转为有限整数并夹取到 [lo, hi]；NaN / Inf / Overflow / 非法类型回退 default。"""
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return int(default)
    if not math.isfinite(f):
        return int(default)
    try:
        v = int(f)
    except (TypeError, ValueError, OverflowError):
        return int(default)
    if lo is not None:
        v = max(int(lo), v)
    if hi is not None:
        v = min(int(hi), v)
    return v

DEFAULT_KEY_CONFIG = {
    "attack_key": "z",
    # 群攻开关：勾选后，攻击范围内 ≥2 只 monster 用群体攻击键；
    # 不勾选或只有 1 只时仍按普通攻击键（= 单体攻击）。
    "group_attack_enabled": False,
    "group_attack_key": "x",
    # 聚怪总开关：勾选后，平台巡逻/双层/多层/全图巡路会把角色先移到
    # 「能同时覆盖最多怪物」的站位再开打；未勾选则怪一进攻击范围就直接打。
    "group_enemy_enabled": False,
    "jump_key": "c",
    "teleport_key": "g",
    "loot_enabled": False,
    "loot_key": "z",
    # 自动吃药：总开关（勾选才启用 OCR 识别与脚本按键）；加血 / 加蓝键（界面可改）；
    # 阈值为百分比（0=关闭，低于该值才按）
    "potion_enabled": False,
    "heal_key": "1",
    "mana_key": "2",
    "hp_potion_pct": 0,
    "mp_potion_pct": 0,
    "input_backend": "serial",         # serial=物理串口；foreground=前台；background=窗口后台
    "allow_local_fallback": False,     # B1: serial 后端下默认禁止串口故障回退本机 SendInput
    "serial_port": "",                 # 物理输出串口，如 COM4；留空自动选 USB 串口
    # 手动键鼠转发：目标窗口（通常是 Moonlight）。hwnd=0 表示未选择，
    # 启用转发时优先用该句柄，其次复用窗口抓取的句柄，最后自动找 Moonlight。
    "manual_forward_window_hwnd": 0,
    "manual_forward_window_title": "",
    "ugp1_token_hex": "",              # UGP1 桥接配对密钥（64 HEX，明文保存在本文件）
    "ugp1_mouse_gain": 1.0,            # Moonlight 远端增益：实际位移/发送位移
    # UGP1 鼠标输出总开关：默认关闭（MOVE/CLICK/预热点击不发给 Moonlight，
    # 只保留连接/状态/提示与预览标注）；界面勾选后恢复实际发送。
    "ugp1_mouse_output_enabled": False,
    # 小游戏点击预热：每局 shapes 进入时先点一下抢远端焦点。
    # 坐标是 Moonlight 窗口客户区像素（左上角为原点），必须落在无交互空白处；
    # 默认在图形舞台上方正中，识别到图形/按钮时会自动避让。
    "ugp1_prewarm_click": [740, 100],
    # OBS 桥接租约结束后的 ESC 收尾：与脚本侧 UM/jc 收尾一致，
    # 指令结束（end/断开/超时）后延迟随机时长按一次 ESC（拟人化按住）。
    "bridge_esc_enabled": True,
    "bridge_esc_delay_s": [3.5, 6.5],   # 结束→按 ESC 的等待时长（秒，随机）
    "bridge_esc_hold_ms": [55, 110],    # ESC 按住时长（毫秒，右偏对数正态）
    # ESC 后点击（完全复刻脚本侧 UM 收尾）：识别区内随机走一段再点左键
    "bridge_esc_click_enabled": True,
    "bridge_esc_click_move_px": [30, 120],   # 随机移动距离（屏幕像素）
    "bridge_esc_click_region_margin_px": 8.0,  # 距识别区边界留白
    "bridge_esc_click_tries": 8,              # 随机方向重试次数
    # 脚本桥接（TCP NDJSON 服务）：OBS 插件「Script Bridge Host/Port」填同一对值。
    # 只监听本机回环，插件在另一台机时需自行改 host 并评估暴露面。
    "bridge_host": "127.0.0.1",
    "bridge_port": 24910,
    "bridge_auto_connect": False,      # 脚本桥接总开关：勾选时开启脚本自动连接，未勾选不启用
    "lie_detect_enabled": True,        # 测谎弹窗检测开关（本地 OpenCV 低频后台线程）
    "lie_detect_loose": False,         # 测谎弹窗宽松模式（无标题时校验纹理与外框）
    "lie_detect_interval_ms": 500,     # 测谎弹窗检测间隔（毫秒，默认 500ms = 2 次/秒）
    "lie_detect_action": "stop",       # 命中测谎动作：stop=停止脚本；pause=暂停脚本；alert_only=仅告警
    "lie_detect_wechat": True,         # 命中测谎弹窗时发企业微信提醒
    "lie_detect_beep": True,           # 命中测谎弹窗时本地提示音
    "grind_mode": "platform_patrol",     # platform_patrol=平台巡逻；dual_layer=双层挂机；multi_layer=多层挂机；patrol=全图巡路
    "detect_fps": 12,                  # 屏幕/窗口抓图与识别提交的帧率上限（5~20）
    "tolerance_px": 12,                # 平台挂机的容错半径（小地图像素）
    "patrol_range_w_px": 600,           # 平台巡逻寻怪长方形的水平总宽（屏幕像素，圆心=realme）
    "patrol_range_h_px": 600,           # 平台巡逻寻怪长方形的垂直总高（屏幕像素）
    # 平台巡逻瞬移接近：目标 monster 与 realme 距离超过该值（屏幕像素）时，
    # 改用「方向键 + 瞬移键」接近；进入该距离内恢复普通走位。0=关闭。
    "patrol_teleport_dist_px": 200,
    # 瞬移接近总开关：关闭时完全退回普通走位（界面未勾选即关闭）
    "patrol_teleport_enabled": True,
    # 瞬移按键时序：dir_then_key=按住方向键再按瞬移键；key_then_dir=先按瞬移键再给方向
    "patrol_teleport_order": "dir_then_key",
    "platform_center": {"x": None, "y": None,
                        "zone_w": 0, "zone_h": 0,
                        "nx": None, "ny": None},
    "preview_hold_ms": 250,            # 预览层 realme 短时保持（仅显示，不改识别/脚本）
    "realme_class": "realme",
    # realme 高分辨率放大区：围绕上一帧主角色位置裁剪小块（框尺寸 × zoom_scale）
    # 单独送检，只跑 realme 类别，坐标映射回外层画面。主角在整图占比小时，
    # 低分辨率整块推理容易漏检/低置信，放大区把有效分辨率提高约 zoom_scale 倍。
    "realme_zoom_enabled": True,
    "realme_zoom_scale": 3.0,          # 放大倍数（>1 才启用；1.0=关闭）
    "realme_zoom_skip_conf": 0.55,     # outer 检出置信度≥该值时跳过放大区二次推理
    "realme_zoom_skip_age_s": 0.30,    # outer 检出宽限期（秒）
    "hud_mask_enabled": True,          # 外层送检副本遮挡已框选 HUD（小地图/血蓝条）
    "hud_mask_bottom_px": 0,           # 额外遮挡底部固定像素条（默认 0，防误遮底层地面/掉落物）
    "realme_facing_l": "left",       # realme_l 朝向：left/right/middle/none
    "realme_facing_m": "right",      # realme_m 朝向
    "realme_facing_r": "middle",     # realme_r 朝向
    # ---- 全图巡路 · 驻留点拟人化（A+B；界面暂无控件，可直接改本文件/脚本 CONFIG）----
    "fullmap_dwell_point_mode": "arrival_bias",    # center=平台几何中心；arrival_bias=到达偏置+前瞻站位（#19 默认改 arrival_bias）
    "fullmap_dwell_bias_forward_px": [10.0, 40.0], # A：落地后朝当前朝向小步偏移范围（px）
    "fullmap_dwell_lookahead_gap_px": [15.0, 40.0],# B：朝下一动作触发点靠近，提前停下余量（px）
    "fullmap_dwell_danger_radius_px": 18.0,        # 梯绳/传送门/下跳触发点排除半径（px）
    "fullmap_dwell_repeat_shift_px": 20.0,         # 同平台重复访问最小错位（px）
    "fullmap_dwell_stay_prob": 0.30,               # 原地驻留概率（0~1；落点安全且去重不冲突时）
    "fullmap_roam_prob": 0.30,                     # 到目标台后无怪时顺路多走半段的概率（0~1，中途过路台不触发）
    "fullmap_interrupt_observe_s": [0.0, 0.0],     # 攻击中断/战斗结束后的观察停顿（s）；2026-12-20 用户要求去掉 → (0,0) 不等
    "ui_verbose_log": False,                       # 详细日志开关：False=仅保留关键信息（隐藏全图画布/参考/预览等刷屏日志）
    "vital_mode": "color",                         # 血蓝条识别模式：color=像素色条极速(<0.2ms)；ocr=EasyOCR
    "fullmap_enable_jump_grab": True,              # 全图巡路动作开关：允许跳抓绳/梯
    "fullmap_enable_rope_jump": True,              # 全图巡路动作开关：允许绳上左右跳
    "fullmap_enable_long_drop": True,              # 全图巡路动作开关：允许长落/大跳落
    "fullmap_prefer_most_mobs": False,             # 全图巡路：视野怪多优先（默认关闭，支持界面热开关）
    "fullmap_scroll_capture": False,              # 画布视图：采集卷轴拼接素材（落盘截图）
    "fullmap_data_dir": r"E:\w11\XUEXI\mxdjson\data",  # 地图数据目录（兼容 data 或 data/maps）
    "fullmap_combat_enabled": True,               # 全图巡路边走边打开关
    "realme_still_stop_s": 120.0,                 # 静止看门狗停机时长（秒，0=关闭）
    "attack_mouse_enabled": True,                 # 攻击间隙随机鼠标微抖/游走开关
    "normal_enable": True,                        # False=仅测谎监督模式（不打怪/不移动）
    "jc_alert_enabled": True,                     # 测谎企业微信提醒开关
    "jc_result_esc_enabled": True,                # 测谎结束自动按 ESC 开关
    # ---- 告警与测谎录像（界面可配，脚本启动读取）----
    "attack_stall_warn_s": 60.0,                  # 长时间未攻击看门狗提醒阈值（秒）
    "away_alert_enabled": True,                   # 离区提醒总开关
    "away_alert_after_s": 300.0,                  # 离开挂机区域超过该时长提醒（秒）
    "jz_alert_enabled": True,                     # 卷轴出现企业微信提醒开关
    "jc_rec_enabled": True,                       # 测谎小游戏自动录像开关
    "jc_rec_dir": r"E:\w11\自动\测谎截图",      # 测谎录像保存目录
    "realme_id": "Sakalili",
    "realme_hat_enabled": True,
    "realme_hat_hsv": [],
    "realme_star_enabled": True,       # 头顶金色五角星辅助（只加分不扣分）
    "monster_prefix": "monster",       # 类名以此开头都算 monster：monster、monster1…
    "jz_prefix": "jz",                 # 类名以此开头都算卷轴：jz、jz10…（脚本据此提醒）
    # ---- 拟人化（脚本读取；界面暂无控件，可直接改本文件或运行时改脚本 CONFIG）----
    "human_enabled": True,             # 总开关：False 时下面所有停顿/转身退回零延迟
    # 毫秒区间写成 [lo, hi]（随机取值），也接受单个数字
    "human_attack_reaction_ms": [30, 90],   # 锁定/换目标 → 按住攻击键的反应延迟（与点按重叠）
    "human_attack_stand_ms": [30, 100],     # 巡逻走位 → 开打前的站定
    "human_attack_switch_ms": [40, 100],    # 释放旧锁 → 锁定新目标的犹豫
    "human_turn_follow_ms": [40, 110],      # 反向时旧方向继续走的惯性
    "human_turn_windup_ms": [20, 60],       # 收脚 → 按新方向的枢轴间隔
    "human_turn_overshoot_tap_ms": 0,       # 换向反按时长（0=关闭）
    "human_atk_turn_windup_ms": [30, 90],   # 攻击换向枢轴
    "human_tap_hold_ms": [80, 150],         # 方向点按 / 补方向的按住时长
    # 右偏对数正态：所有「时长类」随机量按右偏分布采样（多数快、偶尔慢）；
    # 关闭即退回均匀分布与固定节拍。位置抖动/概率/相位不受影响。
    "human_lognorm_enabled": True,
    "realme_facing_ttl_s": 1.5,             # realme 后缀朝向有效期（秒）
    # ---- 键盘节奏层（默认开启低风险高性价比项，burst 保持关闭防降效）----
    "human_rhythm_enabled": True,           # 1/f 节奏慢漂移
    "human_rhythm_tau_s": 30.0,             # 漂移时间常数（秒）
    "human_rhythm_range": [0.82, 1.22],     # 节奏因子波动范围
    "human_burst_enabled": False,           # 爆发-停顿结构（默认关，避免拖慢效率）
    "human_burst_n": [3, 8],                # 爆发期操作次数
    "human_burst_pause_s": [0.5, 3.0],      # 长停顿时长（秒）
    "human_burst_prob": 0.65,               # 触发长停顿概率
    "human_exgauss_enabled": True,          # 反应时 ex-Gaussian
    "human_hick_enabled": True,             # Hick 律换目标犹豫
    "human_hick_a_s": 0.12,
    "human_hick_b_s": 0.06,
    "human_release_jitter_ms": [10, 30],    # 松键时点抖动（0=关闭，或 [lo, hi]）
    "human_combo_gap_ms": 0,                # 组合键内时差（0=关闭，或 [lo, hi]）
    # ---- 鼠标增强拟人化（能力层 move_to_screen；与默认曲线对齐）----
    "um_min_jerk": True,                    # min-jerk 钟形速度剖面
    "um_ballistic": False,                  # 两阶段瞄准（弹道+修正，按需开启）
    "um_bezier": True,                      # 贝塞尔路径
    "um_curvature_slow": False,             # 曲率-速度耦合
    "um_ou_noise": True,                    # OU 低频微颤
    "um_ou_tau_s": 0.08,
    "um_ou_gain": 0.05,
    "um_fitts": True,                       # Fitts 律时长模型
    "um_fitts_a": 0.10,
    "um_fitts_b": 0.06,
    # 攻击范围：角色朝向前方的像素距离 + 上下各方向；矩形随朝向旋转
    "attack_range": {"up": 150, "down": 150, "forward": 250},
    # 群攻范围（仅当 group_attack_enabled=True 时生效）：按群攻方向向前或向左右延伸的像素
    "group_attack_range": 250,
    # 群攻方向模式：forward=只向前方（跟随 realme 朝向）；both=两边都攻击（左右对称）
    "group_attack_direction": "both",
    "timed_keys": [
        {"enabled": True, "key": "1", "hold": 0.5, "interval": 420.0},
        {"enabled": False, "key": "2", "hold": 0.02, "interval": 60.0},
        {"enabled": False, "key": "3", "hold": 0.02, "interval": 120.0},
        {"enabled": False, "key": "4", "hold": 0.02, "interval": 300.0},
    ],
}

# 拟人化参数：界面暂无控件，保存时按字段整体透传，避免被默认值覆盖
HUMAN_CFG_FIELDS = (
    "human_enabled",
    "human_attack_reaction_ms",
    "human_attack_stand_ms",
    "human_attack_switch_ms",
    "human_turn_follow_ms",
    "human_turn_windup_ms",
    "human_turn_overshoot_tap_ms",
    "human_atk_turn_windup_ms",
    "human_tap_hold_ms",
    "human_lognorm_enabled",
    "realme_facing_ttl_s",
    "human_rhythm_enabled",
    "human_rhythm_tau_s",
    "human_rhythm_range",
    "human_burst_enabled",
    "human_burst_n",
    "human_burst_pause_s",
    "human_burst_prob",
    "human_exgauss_enabled",
    "human_hick_enabled",
    "human_hick_a_s",
    "human_hick_b_s",
    "human_release_jitter_ms",
    "human_combo_gap_ms",
    "um_min_jerk",
    "um_ballistic",
    "um_bezier",
    "um_curvature_slow",
    "um_ou_noise",
    "um_ou_tau_s",
    "um_ou_gain",
    "um_fitts",
    "um_fitts_a",
    "um_fitts_b",
    "bridge_esc_enabled",
    "bridge_esc_delay_s",
    "bridge_esc_hold_ms",
    "bridge_esc_click_enabled",
    "bridge_esc_click_move_px",
    "bridge_esc_click_region_margin_px",
    "bridge_esc_click_tries",
)

# 全图巡路驻留点拟人化（A+B）：界面暂无控件，保存时按字段透传，避免被默认值覆盖
FULLMAP_DWELL_CFG_FIELDS = (
    "fullmap_dwell_point_mode",
    "fullmap_dwell_bias_forward_px",
    "fullmap_dwell_lookahead_gap_px",
    "fullmap_dwell_danger_radius_px",
    "fullmap_dwell_repeat_shift_px",
    "fullmap_dwell_stay_prob",
    "fullmap_roam_prob",
    "fullmap_interrupt_observe_s",
)


def key_config_path() -> str:
    """配置文件路径：程序目录（exe 同目录；源码运行是 outputs/）。"""
    return os.path.join(app_dir(), KEY_CONFIG_NAME)


def _coerce(data) -> dict:
    """把任意输入收敛成完整、类型正确的配置；缺失字段用默认值补齐。"""
    out = {
        "attack_key": str(DEFAULT_KEY_CONFIG["attack_key"]),
        "group_attack_enabled": bool(DEFAULT_KEY_CONFIG["group_attack_enabled"]),
        "group_attack_key": str(DEFAULT_KEY_CONFIG["group_attack_key"]),
        "group_enemy_enabled": bool(DEFAULT_KEY_CONFIG["group_enemy_enabled"]),
        "jump_key": str(DEFAULT_KEY_CONFIG["jump_key"]),
        "teleport_key": str(DEFAULT_KEY_CONFIG["teleport_key"]),
        "loot_enabled": bool(DEFAULT_KEY_CONFIG["loot_enabled"]),
        "loot_key": str(DEFAULT_KEY_CONFIG["loot_key"]),
        "potion_enabled": bool(DEFAULT_KEY_CONFIG["potion_enabled"]),
        "heal_key": str(DEFAULT_KEY_CONFIG["heal_key"]),
        "mana_key": str(DEFAULT_KEY_CONFIG["mana_key"]),
        "hp_potion_pct": int(DEFAULT_KEY_CONFIG["hp_potion_pct"]),
        "mp_potion_pct": int(DEFAULT_KEY_CONFIG["mp_potion_pct"]),
        "input_backend": str(DEFAULT_KEY_CONFIG["input_backend"]),
        "serial_port": str(DEFAULT_KEY_CONFIG["serial_port"]),
        "manual_forward_window_hwnd": int(
            DEFAULT_KEY_CONFIG["manual_forward_window_hwnd"]),
        "manual_forward_window_title": str(
            DEFAULT_KEY_CONFIG["manual_forward_window_title"]),
        "ugp1_token_hex": str(DEFAULT_KEY_CONFIG["ugp1_token_hex"]),
        "ugp1_mouse_gain": float(DEFAULT_KEY_CONFIG["ugp1_mouse_gain"]),
        "ugp1_mouse_output_enabled": bool(
            DEFAULT_KEY_CONFIG["ugp1_mouse_output_enabled"]),
        "ugp1_prewarm_click": list(DEFAULT_KEY_CONFIG["ugp1_prewarm_click"]),
        "bridge_host": str(DEFAULT_KEY_CONFIG["bridge_host"]),
        "bridge_port": int(DEFAULT_KEY_CONFIG["bridge_port"]),
        "bridge_auto_connect": bool(DEFAULT_KEY_CONFIG["bridge_auto_connect"]),
        "lie_detect_enabled": bool(DEFAULT_KEY_CONFIG["lie_detect_enabled"]),
        "lie_detect_loose": bool(DEFAULT_KEY_CONFIG["lie_detect_loose"]),
        "lie_detect_interval_ms": int(DEFAULT_KEY_CONFIG["lie_detect_interval_ms"]),
        "lie_detect_action": str(DEFAULT_KEY_CONFIG["lie_detect_action"]),
        "lie_detect_wechat": bool(DEFAULT_KEY_CONFIG["lie_detect_wechat"]),
        "lie_detect_beep": bool(DEFAULT_KEY_CONFIG["lie_detect_beep"]),
        "bridge_esc_enabled": bool(DEFAULT_KEY_CONFIG["bridge_esc_enabled"]),
        "bridge_esc_delay_s": list(DEFAULT_KEY_CONFIG["bridge_esc_delay_s"]),
        "bridge_esc_hold_ms": list(DEFAULT_KEY_CONFIG["bridge_esc_hold_ms"]),
        "bridge_esc_click_enabled": bool(DEFAULT_KEY_CONFIG["bridge_esc_click_enabled"]),
        "bridge_esc_click_move_px": list(DEFAULT_KEY_CONFIG["bridge_esc_click_move_px"]),
        "bridge_esc_click_region_margin_px": float(
            DEFAULT_KEY_CONFIG["bridge_esc_click_region_margin_px"]),
        "bridge_esc_click_tries": int(DEFAULT_KEY_CONFIG["bridge_esc_click_tries"]),
        "grind_mode": str(DEFAULT_KEY_CONFIG["grind_mode"]),
        "detect_fps": int(DEFAULT_KEY_CONFIG["detect_fps"]),
        "tolerance_px": int(DEFAULT_KEY_CONFIG["tolerance_px"]),
        "patrol_range_w_px": int(DEFAULT_KEY_CONFIG["patrol_range_w_px"]),
        "patrol_range_h_px": int(DEFAULT_KEY_CONFIG["patrol_range_h_px"]),
        "patrol_teleport_dist_px": int(
            DEFAULT_KEY_CONFIG["patrol_teleport_dist_px"]),
        "patrol_teleport_enabled": bool(
            DEFAULT_KEY_CONFIG["patrol_teleport_enabled"]),
        "patrol_teleport_order": str(
            DEFAULT_KEY_CONFIG["patrol_teleport_order"]),
        "platform_center": dict(DEFAULT_KEY_CONFIG["platform_center"]),
        "preview_hold_ms": int(DEFAULT_KEY_CONFIG["preview_hold_ms"]),
        "realme_class": str(DEFAULT_KEY_CONFIG["realme_class"]),
        "realme_facing_l": str(DEFAULT_KEY_CONFIG["realme_facing_l"]),
        "realme_facing_m": str(DEFAULT_KEY_CONFIG["realme_facing_m"]),
        "realme_facing_r": str(DEFAULT_KEY_CONFIG["realme_facing_r"]),
        "realme_id": str(DEFAULT_KEY_CONFIG["realme_id"]),
        "realme_hat_enabled": bool(DEFAULT_KEY_CONFIG["realme_hat_enabled"]),
        "realme_hat_hsv": list(DEFAULT_KEY_CONFIG["realme_hat_hsv"]),
        "realme_star_enabled": bool(DEFAULT_KEY_CONFIG["realme_star_enabled"]),
        "monster_prefix": str(DEFAULT_KEY_CONFIG["monster_prefix"]),
        "jz_prefix": str(DEFAULT_KEY_CONFIG["jz_prefix"]),
        "attack_range": dict(DEFAULT_KEY_CONFIG["attack_range"]),
        "group_attack_range": int(DEFAULT_KEY_CONFIG["group_attack_range"]),
        "group_attack_direction": str(DEFAULT_KEY_CONFIG["group_attack_direction"]),
        "timed_keys": [dict(s) for s in DEFAULT_KEY_CONFIG["timed_keys"]],
        # 全图巡路：主界面搜索框选定的地图 id（非 DEFAULT 字段，给空默认）
        "fullmap_map_id": "",
        "fullmap_map_json": "",
        "fullmap_data_dir": str(DEFAULT_KEY_CONFIG["fullmap_data_dir"]),
        "fullmap_combat_enabled": bool(DEFAULT_KEY_CONFIG["fullmap_combat_enabled"]),
        "fullmap_prefer_most_mobs": bool(DEFAULT_KEY_CONFIG["fullmap_prefer_most_mobs"]),
        "realme_zoom_enabled": bool(DEFAULT_KEY_CONFIG["realme_zoom_enabled"]),
        "realme_still_stop_s": float(DEFAULT_KEY_CONFIG["realme_still_stop_s"]),
        "attack_mouse_enabled": bool(DEFAULT_KEY_CONFIG["attack_mouse_enabled"]),
        "normal_enable": bool(DEFAULT_KEY_CONFIG["normal_enable"]),
        "jc_alert_enabled": bool(DEFAULT_KEY_CONFIG["jc_alert_enabled"]),
        "jc_result_esc_enabled": bool(DEFAULT_KEY_CONFIG["jc_result_esc_enabled"]),
        # 全图巡路：巡路平台/绳梯多选，按地图保存 {map_id: [id...]}；空 = 全图巡路
        "fullmap_platform_whitelist": {},
        "fullmap_ladder_whitelist": {},
        # 全图巡路：拉黑平台/绳子，按地图保存 {map_id: {"platforms": [...], "ladders": [...]}}
        "fullmap_platform_blacklist": {},
        "fullmap_dwell_point_mode": str(DEFAULT_KEY_CONFIG["fullmap_dwell_point_mode"]),
        "fullmap_dwell_bias_forward_px": list(DEFAULT_KEY_CONFIG["fullmap_dwell_bias_forward_px"]),
        "fullmap_dwell_lookahead_gap_px": list(DEFAULT_KEY_CONFIG["fullmap_dwell_lookahead_gap_px"]),
        "fullmap_dwell_danger_radius_px": float(DEFAULT_KEY_CONFIG["fullmap_dwell_danger_radius_px"]),
        "fullmap_dwell_repeat_shift_px": float(DEFAULT_KEY_CONFIG["fullmap_dwell_repeat_shift_px"]),
        "fullmap_dwell_stay_prob": float(DEFAULT_KEY_CONFIG["fullmap_dwell_stay_prob"]),
        "fullmap_roam_prob": float(DEFAULT_KEY_CONFIG["fullmap_roam_prob"]),
        "fullmap_interrupt_observe_s": list(DEFAULT_KEY_CONFIG["fullmap_interrupt_observe_s"]),
        "ui_verbose_log": bool(DEFAULT_KEY_CONFIG["ui_verbose_log"]),
        "fullmap_scroll_capture": bool(DEFAULT_KEY_CONFIG["fullmap_scroll_capture"]),
        "attack_stall_warn_s": float(DEFAULT_KEY_CONFIG["attack_stall_warn_s"]),
        "away_alert_enabled": bool(DEFAULT_KEY_CONFIG["away_alert_enabled"]),
        "away_alert_after_s": float(DEFAULT_KEY_CONFIG["away_alert_after_s"]),
        "jz_alert_enabled": bool(DEFAULT_KEY_CONFIG["jz_alert_enabled"]),
        "jc_rec_enabled": bool(DEFAULT_KEY_CONFIG["jc_rec_enabled"]),
        "jc_rec_dir": str(DEFAULT_KEY_CONFIG["jc_rec_dir"]),
        "allow_local_fallback": bool(DEFAULT_KEY_CONFIG["allow_local_fallback"]),
        "hud_mask_enabled": bool(DEFAULT_KEY_CONFIG["hud_mask_enabled"]),
        "hud_mask_bottom_px": int(DEFAULT_KEY_CONFIG["hud_mask_bottom_px"]),
        "vital_mode": str(DEFAULT_KEY_CONFIG["vital_mode"]),
        "fullmap_enable_jump_grab": bool(DEFAULT_KEY_CONFIG["fullmap_enable_jump_grab"]),
        "fullmap_enable_rope_jump": bool(DEFAULT_KEY_CONFIG["fullmap_enable_rope_jump"]),
        "fullmap_enable_long_drop": bool(DEFAULT_KEY_CONFIG["fullmap_enable_long_drop"]),
        "realme_zoom_scale": float(DEFAULT_KEY_CONFIG["realme_zoom_scale"]),
        "realme_zoom_skip_conf": float(DEFAULT_KEY_CONFIG["realme_zoom_skip_conf"]),
        "realme_zoom_skip_age_s": float(DEFAULT_KEY_CONFIG["realme_zoom_skip_age_s"]),
        "combat_fence": None,
    }
    for _name in HUMAN_CFG_FIELDS:
        _def = DEFAULT_KEY_CONFIG[_name]
        out[_name] = list(_def) if isinstance(_def, list) else _def
    if not isinstance(data, dict):
        return out
    # 拟人化/鼠标增强字段：界面暂无控件，外部直接改 key_config.json 的值要透传
    # 进来（历史实现只填默认、丢弃 data 值，导致外部修改对主程序侧无效）。
    for _name in HUMAN_CFG_FIELDS:
        if _name not in data:
            continue
        _def = DEFAULT_KEY_CONFIG[_name]
        _v = data[_name]
        if _name in ("human_release_jitter_ms", "human_combo_gap_ms"):
            if isinstance(_v, (list, tuple)) and len(_v) >= 2:
                try:
                    _a, _b = float(_v[0]), float(_v[1])
                    if math.isfinite(_a) and math.isfinite(_b):
                        _a, _b = max(0.0, min(500.0, _a)), max(0.0, min(500.0, _b))
                        out[_name] = [_a, _b] if _a <= _b else [_b, _a]
                except (TypeError, ValueError, OverflowError):
                    pass
            elif isinstance(_v, (int, float)) and not isinstance(_v, bool):
                if math.isfinite(float(_v)):
                    out[_name] = max(0.0, min(500.0, float(_v)))
        elif isinstance(_def, list):
            if isinstance(_v, (list, tuple)) and len(_v) >= len(_def):
                _elem_type = type(_def[0]) if _def else float
                _clean_list = []
                _bad = False
                for _item in _v[:len(_def)]:
                    if isinstance(_item, bool):
                        _bad = True
                        break
                    try:
                        _fv = float(_item)
                    except (TypeError, ValueError, OverflowError):
                        _bad = True
                        break
                    if not math.isfinite(_fv):
                        _bad = True
                        break
                    _clean_list.append(int(_fv) if _elem_type is int else _fv)
                if not _bad:
                    out[_name] = _clean_list
        elif isinstance(_def, bool):
            if isinstance(_v, str):
                out[_name] = _v.strip().lower() in ("1", "true", "yes", "on")
            else:
                out[_name] = bool(_v)
        elif isinstance(_def, int):
            _iv = _finite_int(_v, _def)
            out[_name] = _iv
        elif isinstance(_def, float):
            out[_name] = _finite_float(_v, _def)
        else:
            try:
                _cv = type(_def)(_v)
                if isinstance(_cv, float) and not math.isfinite(_cv):
                    continue
                out[_name] = _cv
            except (TypeError, ValueError, OverflowError):
                pass
    out["fullmap_map_id"] = str(data.get("fullmap_map_id") or "").strip()[:32]
    out["fullmap_map_json"] = str(data.get("fullmap_map_json") or "").strip()[:512]
    _fdir = str(data.get("fullmap_data_dir") or "").strip()[:512]
    if _fdir:
        out["fullmap_data_dir"] = _fdir
    # 巡路平台/绳梯多选：{map_id: [id...]}；非法项丢弃，避免坏配置拖垮巡路
    for _wl_key in ("fullmap_platform_whitelist", "fullmap_ladder_whitelist"):
        _whitelist = data.get(_wl_key)
        if isinstance(_whitelist, dict):
            clean = {}
            for _mid, _raw_ids in list(_whitelist.items())[:512]:
                _mid_s = str(_mid or "").strip()[:32]
                if not _mid_s or not isinstance(_raw_ids, (list, tuple, set)):
                    continue
                _ids = []
                for _v in list(_raw_ids)[:256]:
                    try:
                        _ids.append(int(_v))
                    except (TypeError, ValueError, OverflowError):
                        continue
                if _ids:
                    clean[_mid_s] = sorted(set(_ids))
            out[_wl_key] = clean
    # 拉黑平台/绳子：{map_id: {"platforms": [pid...], "ladders": [lid...]}}
    _blacklist = data.get("fullmap_platform_blacklist")
    if isinstance(_blacklist, dict):
        clean = {}
        for _mid, _ent in list(_blacklist.items())[:512]:
            _mid_s = str(_mid or "").strip()[:32]
            if not _mid_s or not isinstance(_ent, dict):
                continue
            _pids, _lids = [], []
            _raw_p = _ent.get("platforms")
            if isinstance(_raw_p, (list, tuple, set)):
                for _v in list(_raw_p)[:256]:
                    try:
                        _pids.append(int(_v))
                    except (TypeError, ValueError, OverflowError):
                        continue
            _raw_l = _ent.get("ladders")
            if isinstance(_raw_l, (list, tuple, set)):
                for _v in list(_raw_l)[:256]:
                    try:
                        _lids.append(int(_v))
                    except (TypeError, ValueError, OverflowError):
                        continue
            if _pids or _lids:
                clean[_mid_s] = {"platforms": sorted(set(_pids)),
                                 "ladders": sorted(set(_lids))}
        out["fullmap_platform_blacklist"] = clean
    # 驻留点拟人化（A+B）：模式白名单 + 区间/数值夹紧，非法值保持默认。
    _dwell_mode = str(data.get("fullmap_dwell_point_mode") or "").strip().lower()
    if _dwell_mode in ("center", "arrival_bias"):
        out["fullmap_dwell_point_mode"] = _dwell_mode
    for field in ("fullmap_dwell_bias_forward_px", "fullmap_dwell_lookahead_gap_px"):
        raw = data.get(field)
        if isinstance(raw, (list, tuple)) and len(raw) >= 2:
            try:
                lo, hi = float(raw[0]), float(raw[1])
                if math.isfinite(lo) and math.isfinite(hi):
                    if hi < lo:
                        lo, hi = hi, lo
                    out[field] = [max(0.0, min(500.0, lo)), max(0.0, min(500.0, hi))]
            except (TypeError, ValueError, OverflowError):
                pass
    for field, cap in (("fullmap_dwell_danger_radius_px", 200.0),
                       ("fullmap_dwell_repeat_shift_px", 500.0)):
        out[field] = _finite_float(data.get(field, out[field]), out[field], 0.0, cap)
    out["fullmap_dwell_stay_prob"] = _finite_float(
        data.get("fullmap_dwell_stay_prob", out["fullmap_dwell_stay_prob"]),
        out["fullmap_dwell_stay_prob"], 0.0, 1.0)
    out["fullmap_roam_prob"] = _finite_float(
        data.get("fullmap_roam_prob", out["fullmap_roam_prob"]),
        out["fullmap_roam_prob"], 0.0, 1.0)
    _vlog = data.get("ui_verbose_log", out["ui_verbose_log"])
    if isinstance(_vlog, str):
        _vlog = _vlog.strip().lower() in ("1", "true", "yes", "on")
    out["ui_verbose_log"] = bool(_vlog)
    raw_obs = data.get("fullmap_interrupt_observe_s")
    if isinstance(raw_obs, (list, tuple)) and len(raw_obs) >= 2:
        try:
            lo, hi = float(raw_obs[0]), float(raw_obs[1])
            if math.isfinite(lo) and math.isfinite(hi):
                if hi < lo:
                    lo, hi = hi, lo
                out["fullmap_interrupt_observe_s"] = [
                    max(0.0, min(10.0, lo)), max(0.0, min(10.0, hi))]
        except (TypeError, ValueError, OverflowError):
            pass
    for field in ("attack_key", "group_attack_key", "jump_key", "teleport_key",
                  "loot_key", "heal_key", "mana_key"):
        key = str(data.get(field) or "").strip()
        if key:
            out[field] = key.lower()
    loot_on = data.get("loot_enabled", out["loot_enabled"])
    if isinstance(loot_on, str):
        loot_on = loot_on.strip().lower() in ("1", "true", "yes", "on")
    out["loot_enabled"] = bool(loot_on)
    potion_on = data.get("potion_enabled", out["potion_enabled"])
    if isinstance(potion_on, str):
        potion_on = potion_on.strip().lower() in ("1", "true", "yes", "on")
    out["potion_enabled"] = bool(potion_on)
    for field in ("hp_potion_pct", "mp_potion_pct"):
        out[field] = _finite_int(data.get(field, out[field]), out[field], 0, 100)
    # 群攻开关：旧版 attack_mode=group 的配置自动迁移为开启
    grp_en = data.get("group_attack_enabled", None)
    if grp_en is None:
        old_mode = str(data.get("attack_mode") or "").strip().lower()
        grp_en = old_mode == "group"
    if isinstance(grp_en, str):
        grp_en = grp_en.strip().lower() in ("1", "true", "yes", "on")
    out["group_attack_enabled"] = bool(grp_en)
    group_enemy_on = data.get("group_enemy_enabled", out["group_enemy_enabled"])
    if isinstance(group_enemy_on, str):
        group_enemy_on = group_enemy_on.strip().lower() in ("1", "true", "yes", "on")
    out["group_enemy_enabled"] = bool(group_enemy_on)
    # 旧版本默认值是 space / t：两个都还是旧默认时迁移到新默认 c / g
    if out["jump_key"] == "space" and out["teleport_key"] == "t":
        out["jump_key"] = "c"
        out["teleport_key"] = "g"
    # 旧配置迁移：升级前的配置没有 serial_port 字段，input_backend 只可能写过
    # foreground / moonlight。这种情况把旧的 foreground 视为「用户从未选择」，
    # 一次性迁到新的默认物理输出；保存过一次后会带上 serial_port，不再迁移。
    if "serial_port" not in data and "input_backend" in data:
        if str(data.get("input_backend") or "").strip().lower() == "foreground":
            data = dict(data, input_backend="serial")
    backend = str(data.get("input_backend") or "").strip().lower()
    if backend == "moonlight":
        # 已移除 Moonlight SDL 注入后端，旧配置自动迁回物理输出
        out["input_backend"] = "serial"
    elif backend in ("serial", "foreground", "background"):
        out["input_backend"] = backend
    out["serial_port"] = str(data.get("serial_port") or "").strip()[:32]
    try:
        out["manual_forward_window_hwnd"] = max(
            0, int(data.get("manual_forward_window_hwnd") or 0))
    except (TypeError, ValueError):
        pass
    out["manual_forward_window_title"] = str(
        data.get("manual_forward_window_title") or "").strip()[:128]
    token = str(data.get("ugp1_token_hex") or "").strip()
    if token:
        out["ugp1_token_hex"] = token[:128]
    out["ugp1_mouse_gain"] = _finite_float(
        data.get("ugp1_mouse_gain", out["ugp1_mouse_gain"]),
        out["ugp1_mouse_gain"], 0.20, 5.0)
    mouse_out = data.get("ugp1_mouse_output_enabled",
                         out["ugp1_mouse_output_enabled"])
    if isinstance(mouse_out, str):
        mouse_out = mouse_out.strip().lower() in ("1", "true", "yes", "on")
    out["ugp1_mouse_output_enabled"] = bool(mouse_out)
    prewarm = data.get("ugp1_prewarm_click")
    if isinstance(prewarm, (list, tuple)) and len(prewarm) >= 2:
        out["ugp1_prewarm_click"] = [
            _finite_int(prewarm[0], out["ugp1_prewarm_click"][0], 0, 8192),
            _finite_int(prewarm[1], out["ugp1_prewarm_click"][1], 0, 8192)]
    out["bridge_host"] = (str(data.get("bridge_host") or "").strip()[:64]
                          or DEFAULT_KEY_CONFIG["bridge_host"])
    out["bridge_port"] = _finite_int(
        data.get("bridge_port", out["bridge_port"]), out["bridge_port"], 1, 65535)
    mode = str(data.get("grind_mode") or "").strip().lower()
    if mode in ("platform_patrol", "dual_layer", "multi_layer", "patrol"):
        out["grind_mode"] = mode
    out["detect_fps"] = _finite_int(
        data.get("detect_fps", out["detect_fps"]), out["detect_fps"], 5, 20)
    out["tolerance_px"] = _finite_int(
        data.get("tolerance_px", out["tolerance_px"]), out["tolerance_px"], 0, 5000)
    for field in ("patrol_range_w_px", "patrol_range_h_px"):
        out[field] = _finite_int(data.get(field, out[field]), out[field], 0, 5000)
    out["patrol_teleport_dist_px"] = _finite_int(
        data.get("patrol_teleport_dist_px", out["patrol_teleport_dist_px"]),
        out["patrol_teleport_dist_px"], 0, 5000)
    tp_order = str(data.get("patrol_teleport_order") or "").strip().lower()
    if tp_order in ("dir_then_key", "key_then_dir"):
        out["patrol_teleport_order"] = tp_order
    enabled = data.get("patrol_teleport_enabled",
                       out["patrol_teleport_enabled"])
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    out["patrol_teleport_enabled"] = bool(enabled)
    center = data.get("platform_center")
    if isinstance(center, dict):
        def _num(key):
            try:
                val = center.get(key)
                if val is None:
                    return None
                fv = float(val)
                return fv if math.isfinite(fv) else None
            except (TypeError, ValueError, OverflowError):
                return None
        px, py = _num("x"), _num("y")
        nx, ny = _num("nx"), _num("ny")
        zw = _finite_int(center.get("zone_w") or 0, 0, 0)
        zh = _finite_int(center.get("zone_h") or 0, 0, 0)
        out["platform_center"] = {"x": px, "y": py, "nx": nx, "ny": ny,
                                  "zone_w": zw, "zone_h": zh}
    out["preview_hold_ms"] = _finite_int(
        data.get("preview_hold_ms", out["preview_hold_ms"]),
        out["preview_hold_ms"], 0, 2000)
    name = str(data.get("realme_class") or "").strip()
    if name:
        out["realme_class"] = name
    for suffix in ("l", "m", "r"):
        field = "realme_facing_" + suffix
        facing = str(data.get(field, out[field]) or "none").strip().lower()
        if facing in ("left", "right", "middle", "none"):
            out[field] = facing
    rname = str(data.get("realme_id") or "").strip()
    if rname:
        out["realme_id"] = rname[:32]
    hat_on = data.get("realme_hat_enabled", out["realme_hat_enabled"])
    if isinstance(hat_on, str):
        hat_on = hat_on.strip().lower() in ("1", "true", "yes", "on")
    out["realme_hat_enabled"] = bool(hat_on)
    hat_hsv = data.get("realme_hat_hsv")
    if isinstance(hat_hsv, (list, tuple)) and len(hat_hsv) == 3:
        try:
            vals = [float(x) for x in hat_hsv]
            if all(math.isfinite(x) for x in vals):
                h, s, v = (int(x) for x in vals)
                out["realme_hat_hsv"] = [max(0, min(179, h)),
                                         max(0, min(255, s)),
                                         max(0, min(255, v))]
        except (TypeError, ValueError, OverflowError):
            pass
    star_on = data.get("realme_star_enabled", out["realme_star_enabled"])
    if isinstance(star_on, str):
        star_on = star_on.strip().lower() in ("1", "true", "yes", "on")
    out["realme_star_enabled"] = bool(star_on)
    # monster 前缀：兼容旧字段 monster_name；允许写成 "monster*"
    prefix = str(data.get("monster_prefix") or data.get("monster_name") or "").strip()
    if prefix:
        out["monster_prefix"] = prefix.rstrip("*").strip() or "monster"
    # 卷轴前缀：与 monster 同样处理，允许写成 "jz*"
    jz = str(data.get("jz_prefix") or "").strip()
    if jz:
        out["jz_prefix"] = jz.rstrip("*").strip() or "jz"
    # 拟人化：开关 / 毫秒区间 / 标量时长
    human_on = data.get("human_enabled", out["human_enabled"])
    if isinstance(human_on, str):
        human_on = human_on.strip().lower() in ("1", "true", "yes", "on")
    out["human_enabled"] = bool(human_on)
    # 右偏对数正态时长开关：字符串按 1/true/yes/on 解析
    lognorm_on = data.get("human_lognorm_enabled",
                          out.get("human_lognorm_enabled", True))
    if isinstance(lognorm_on, str):
        lognorm_on = lognorm_on.strip().lower() in ("1", "true", "yes", "on")
    out["human_lognorm_enabled"] = bool(lognorm_on)

    def _pair(field, lo, hi):
        raw = data.get(field)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            raw = [raw, raw]
        if not isinstance(raw, (list, tuple)) or len(raw) < 2:
            return
        try:
            a, b = float(raw[0]), float(raw[1])
        except (TypeError, ValueError):
            return
        if not (math.isfinite(a) and math.isfinite(b)):
            return
        a = max(lo, min(hi, a))
        b = max(lo, min(hi, b))
        if b < a:
            a, b = b, a
        out[field] = [a, b]

    for _field in ("human_attack_reaction_ms", "human_attack_stand_ms",
                   "human_attack_switch_ms", "human_turn_follow_ms",
                   "human_turn_windup_ms", "human_atk_turn_windup_ms",
                   "human_tap_hold_ms"):
        _pair(_field, 0.0, 2000.0)
    for _field, _hi in (("human_turn_overshoot_tap_ms", 200.0),
                        ("realme_facing_ttl_s", 10.0)):
        out[_field] = _finite_float(
            data.get(_field, out[_field]), out[_field], 0.0, _hi)
    rng = data.get("attack_range")
    if isinstance(rng, dict):
        # 旧版兼容：如果有 left/right 但没有 forward，取 max(left,right) 作为 forward
        if "forward" not in rng and ("left" in rng or "right" in rng):
            try:
                out["attack_range"]["forward"] = max(
                    int(rng.get("left", 0) or 0),
                    int(rng.get("right", 0) or 0))
            except (TypeError, ValueError):
                pass
        for side in ("up", "down", "forward"):
            try:
                out["attack_range"][side] = max(0, min(3000, int(
                    rng.get(side, out["attack_range"][side]))))
            except (TypeError, ValueError):
                pass
    try:
        out["group_attack_range"] = max(
            0, min(3000, int(data.get("group_attack_range",
                                      out["group_attack_range"]))))
    except (TypeError, ValueError):
        pass
    grp_dir = str(data.get("group_attack_direction") or "").strip().lower()
    if grp_dir in ("forward", "both"):
        out["group_attack_direction"] = grp_dir
    slots = data.get("timed_keys")
    if isinstance(slots, list):
        merged = []
        for i in range(4):
            base = dict(DEFAULT_KEY_CONFIG["timed_keys"][i])
            raw = slots[i] if i < len(slots) and isinstance(slots[i], dict) else {}
            base["enabled"] = bool(raw.get("enabled", base["enabled"]))
            base["key"] = str(raw.get("key", base["key"]) or base["key"]).strip().lower()
            # P2-H10: 严禁 hold=inf/NaN 永久按死按键（上限 60s）
            base["hold"] = _finite_float(raw.get("hold", base["hold"]), base["hold"], 0.0, 60.0)
            base["interval"] = _finite_float(
                raw.get("interval", base["interval"]), base["interval"], 0.01, 86400.0)
            merged.append(base)
        out["timed_keys"] = merged
    # 双层挂机：绳子列表（新格式，支持多根）；旧版单根 rope_line 自动迁移
    ropes_out = []
    raw_ropes = data.get("rope_lines") if isinstance(data, dict) else None
    if isinstance(raw_ropes, list):
        for r in raw_ropes:
            if not isinstance(r, dict):
                continue
            try:
                p1, p2 = r.get("p1"), r.get("p2")
                if not p1 or not p2:
                    continue
                vals = (float(p1[0]), float(p1[1]), float(p2[0]), float(p2[1]))
                if not all(math.isfinite(v) for v in vals):
                    continue
                ropes_out.append({
                    "p1": [vals[0], vals[1]],
                    "p2": [vals[2], vals[3]],
                    "zone_w": int(r.get("zone_w") or 0),
                    "zone_h": int(r.get("zone_h") or 0),
                })
            except (TypeError, ValueError, IndexError):
                continue
    rope = data.get("rope_line") if isinstance(data, dict) else None
    if not ropes_out and isinstance(rope, dict) and rope.get("p1") and rope.get("p2"):
        try:
            vals = (float(rope["p1"][0]), float(rope["p1"][1]),
                    float(rope["p2"][0]), float(rope["p2"][1]))
            if all(math.isfinite(v) for v in vals):
                ropes_out.append({
                    "p1": [vals[0], vals[1]],
                    "p2": [vals[2], vals[3]],
                    "zone_w": int(rope.get("zone_w") or 0),
                    "zone_h": int(rope.get("zone_h") or 0),
                })
        except (TypeError, ValueError, IndexError):
            pass
    if ropes_out:
        out["rope_lines"] = ropes_out
        out["rope_line"] = dict(ropes_out[0])   # 兼容旧版脚本 / 旧配置读取
    # 双层挂机：瞬移点列表（小地图局部坐标，下层→上层用）
    tps_out = []
    raw_tps = data.get("teleport_points") if isinstance(data, dict) else None
    if isinstance(raw_tps, list):
        for t in raw_tps:
            if not isinstance(t, dict):
                continue
            try:
                tx_v, ty_v = float(t.get("x") or 0), float(t.get("y") or 0)
                if not (math.isfinite(tx_v) and math.isfinite(ty_v)):
                    continue
                tps_out.append({
                    "x": tx_v, "y": ty_v,
                    "zone_w": int(t.get("zone_w") or 0),
                    "zone_h": int(t.get("zone_h") or 0),
                })
            except (TypeError, ValueError):
                continue
    if tps_out:
        out["teleport_points"] = tps_out
    # 双层挂机：下跳点列表（上层→下层用，小地图局部坐标）
    dps_out = []
    raw_dps = data.get("drop_points") if isinstance(data, dict) else None
    if isinstance(raw_dps, list):
        for t in raw_dps:
            if not isinstance(t, dict):
                continue
            try:
                dx_v, dy_v = float(t.get("x") or 0), float(t.get("y") or 0)
                if not (math.isfinite(dx_v) and math.isfinite(dy_v)):
                    continue
                dps_out.append({
                    "x": dx_v, "y": dy_v,
                    "zone_w": int(t.get("zone_w") or 0),
                    "zone_h": int(t.get("zone_h") or 0),
                })
            except (TypeError, ValueError):
                continue
    if dps_out:
        out["drop_points"] = dps_out
    # 双层挂机：安全区列表（从 data 透传）
    safes = data.get("safe_zones") if isinstance(data, dict) else None
    if isinstance(safes, list) and safes:
        zones_out = []
        for z in safes:
            if not isinstance(z, dict):
                continue
            try:
                zv = (float(z.get("x") or 0), float(z.get("y") or 0),
                      float(z.get("w") or 0), float(z.get("h") or 0))
                if not all(math.isfinite(v) for v in zv):
                    continue
                zones_out.append({
                    "x": zv[0], "y": zv[1], "w": zv[2], "h": zv[3],
                    "zone_w": int(z.get("zone_w") or 0),
                    "zone_h": int(z.get("zone_h") or 0),
                })
            except (TypeError, ValueError):
                continue
        if zones_out:
            out["safe_zones"] = zones_out
    # P8 战斗电子围栏：小地图局部坐标，允许 None（明确清除）。
    fence = data.get("combat_fence") if isinstance(data, dict) else None
    if isinstance(fence, dict):
        try:
            fx = float(fence.get("x") or 0)
            fy = float(fence.get("y") or 0)
            fw, fh = float(fence.get("w") or 0), float(fence.get("h") or 0)
            if (all(math.isfinite(v) for v in (fx, fy, fw, fh))
                    and fw >= 2 and fh >= 2):
                out["combat_fence"] = {
                    "x": fx, "y": fy, "w": fw, "h": fh,
                    "zone_w": int(fence.get("zone_w") or 0),
                    "zone_h": int(fence.get("zone_h") or 0),
                    "map_id": str(fence.get("map_id") or "")[:32],
                }
                if all(fence.get(k) is not None for k in
                       ("world_x", "world_y", "world_w", "world_h")):
                    wv = (float(fence["world_x"]), float(fence["world_y"]),
                          float(fence["world_w"]), float(fence["world_h"]))
                    if all(math.isfinite(v) for v in wv):
                        out["combat_fence"].update(
                            world_x=wv[0], world_y=wv[1],
                            world_w=wv[2], world_h=wv[3],
                            world_map_id=str(fence.get("world_map_id") or "")[:32])
        except (TypeError, ValueError):
            out["combat_fence"] = None
    _vmode = str(data.get("vital_mode") or out.get("vital_mode", "color")).strip().lower()
    out["vital_mode"] = _vmode if _vmode in ("color", "ocr") else "color"
    for _ef in ("allow_local_fallback",
                "hud_mask_enabled", "realme_zoom_enabled",
                "fullmap_enable_jump_grab", "fullmap_enable_rope_jump",
                "fullmap_enable_long_drop", "fullmap_prefer_most_mobs", "fullmap_scroll_capture",
                "fullmap_combat_enabled", "attack_mouse_enabled",
                "normal_enable", "jc_alert_enabled", "jc_result_esc_enabled",
                "away_alert_enabled", "jz_alert_enabled", "jc_rec_enabled",
                "bridge_auto_connect", "lie_detect_enabled", "lie_detect_loose",
                "lie_detect_wechat", "lie_detect_beep"):
        _ev = data.get(_ef, DEFAULT_KEY_CONFIG[_ef])
        if isinstance(_ev, str):
            _ev = _ev.strip().lower() in ("1", "true", "yes", "on")
        out[_ef] = bool(_ev)
    out["realme_zoom_scale"] = _finite_float(
        data.get("realme_zoom_scale", out["realme_zoom_scale"]),
        out["realme_zoom_scale"], 1.0, 10.0)
    out["realme_zoom_skip_conf"] = _finite_float(
        data.get("realme_zoom_skip_conf", out["realme_zoom_skip_conf"]),
        out["realme_zoom_skip_conf"], 0.0, 1.0)
    out["realme_zoom_skip_age_s"] = _finite_float(
        data.get("realme_zoom_skip_age_s", out["realme_zoom_skip_age_s"]),
        out["realme_zoom_skip_age_s"], 0.0, 10.0)
    out["attack_stall_warn_s"] = _finite_float(
        data.get("attack_stall_warn_s", out["attack_stall_warn_s"]),
        out["attack_stall_warn_s"], 5.0, 3600.0)
    out["away_alert_after_s"] = _finite_float(
        data.get("away_alert_after_s", out["away_alert_after_s"]),
        out["away_alert_after_s"], 5.0, 86400.0)
    out["realme_still_stop_s"] = _finite_float(
        data.get("realme_still_stop_s", out["realme_still_stop_s"]),
        out["realme_still_stop_s"], 0.0, 86400.0)
    _rec_dir = str(data.get("jc_rec_dir") or "").strip()[:512]
    if _rec_dir:
        out["jc_rec_dir"] = _rec_dir
    out["hud_mask_bottom_px"] = _finite_int(
        data.get("hud_mask_bottom_px", DEFAULT_KEY_CONFIG["hud_mask_bottom_px"]),
        int(DEFAULT_KEY_CONFIG["hud_mask_bottom_px"]), 0, 240)
    out["lie_detect_interval_ms"] = _finite_int(
        data.get("lie_detect_interval_ms", out["lie_detect_interval_ms"]),
        out["lie_detect_interval_ms"], 100, 5000)
    _lie_act = str(data.get("lie_detect_action") or out["lie_detect_action"]).strip().lower()
    out["lie_detect_action"] = _lie_act if _lie_act in ("stop", "pause", "alert_only") else "stop"
    return out


def load_key_config() -> dict:
    """读取配置；文件不存在 / 损坏 / 含 NaN/Infinity 时返回默认值。"""
    try:
        with open(key_config_path(), "r", encoding="utf-8") as fh:
            return _coerce(json.load(fh, parse_constant=_reject_json_constant))
    except (OSError, ValueError, TypeError, OverflowError):
        return _coerce(None)


def save_key_config(data: dict) -> None:
    """原子写入配置（禁止 NaN/Infinity）；失败只抛 OSError/ValueError，由调用方记日志。"""
    payload = _coerce(data)
    path = key_config_path()
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with _SAVE_LOCK:
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2, allow_nan=False)
                fh.flush()
                os.fsync(fh.fileno())
            last_err: OSError | None = None
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
                    last_err = None
                    break
                except PermissionError as exc:
                    last_err = exc
                    if attempt < 4:
                        time.sleep(0.02)
            if last_err is not None:
                raise last_err
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            raise
