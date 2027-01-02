# -*- coding: utf-8 -*-
"""demo_follow_me 共用匯入、常數與全域狀態初始化。"""

"""示例 F：平台挂机 / 攻击判定 + UnifiedMonitor 驱动的测谎监督。

总开关
------
`CONFIG["normal_enable"]` 默认 **True**：攻击判定、平台挂机、全图巡路、
抑制攻击键、定时按键全部启用；jc 提醒与录像照常运行。
改成 False 则只运行 jc 提醒 / 抑制 / 录像，不判定攻击、不移动。

当前能力
--------
- jc（测谎小游戏）完全由 UnifiedMonitor（UGP1 接收端）驱动，脚本不再做任何
  jc 本地 CV：宿主 ``app/ugp1_bridge.py`` 把 UM 最近状态原子写到
  ``um_state.json``，脚本读这个文件（路径由宿主注入 ``um_state_path``）；
- 唯一判据：``connected && in_minigame && game_type == "shapes"``。
  进入 shapes → 抑制攻击键/方向键 + 每局一次企业微信提醒 + 开始录像；
- normal_enable=True 时：按宿主外层 YOLO 结果做攻击判定（realme 攻击范围内有
  monster* → 按住攻击键），按小地图纯 CV 的黄菱形走平台挂机 / 全图巡路；
- 卷轴提醒：外层区域 YOLO 检出 jz* 类别（jz、jz10…，前缀可在界面改）→ 企业微信
  推送「出卷轴了！」；同一段连续出现只提醒一次，两次提醒最小间隔 30s（可配），
  发送失败只记日志，不影响主流程。

jc（shapes）状态机
------------------
- 进入：``in_minigame && game_type=="shapes"`` 由假变真（边沿触发，重复帧不重复
  动作）→ 立即松开已按住的攻击键/方向键并锁存抑制，日志 +（可选）提示音 +
  webhook「被测谎了！」，同时开录外层识别区域（同一局一段，按
  game_number/round_id 去重）；
- 结束：上述判据由真变假（**以 ``in_minigame`` 为准**，不看 ``phase``）→ 先等约
  4.5 秒（``jc_result_esc_delay_s``）再按一次 ESC（拟人化按住 30~80ms 随机）→
  在 realme 位置补一次左键点击 → 结束录像 → 解除抑制并恢复挂机。
  ``phase`` 只写诊断日志：
  phase 先进 RESULT/IDLE 但 ``in_minigame`` 仍为 true 时继续等，不提前按；
  ``in_minigame`` 先变 false 时开始计时，满 3 秒才按 ESC；
- 兜底：UM 断线 / ``um_state.json`` 超过 ``jc_um_max_age_s`` 未更新 → 不按 ESC，
  直接解除抑制并结束录像；shapes 持续超过 ``jc_um_shapes_max_s``（默认 30s，
  小游戏正常 20s 左右）→ 按「正常结束」强制收尾（ESC → 恢复挂机），同一局
  不再重复抑制（避免卡在抑制里）；
- F12 急停 / 宿主停止 / 关窗：仍由宿主进程级强杀并 release_all 释放按键。

日志
----
默认精简（CONFIG["log_verbose"]=False）：只保留黄菱形 / realme 两条主线、
jc 进入/结束、抑制切换、启动提示与必要异常；移动、按键、录像、webhook 等
诊断日志静默。排查时改 True 可恢复全部诊断日志。

检测与坐标
----------
- 外层区域：monster*（monster、monster1、monster2…）/ realme*（realme、realme_l、
  realme_m、realme_r…，类别名包含 realme 即算主角，后缀 l/m/r 表示朝左/朝右/朝中间）；
- 小地图区域：纯 CV 黄菱形/红圆/橙圆，平台挂机以黄菱形为中心；
- jc 状态：只读 ``um_state.json``，不再有 jc 子区域、不再读 jc 检测框；
- 每条检测自带 zone / region / screen_center，脚本不跨块配对。

启动与安全
----------
- 启动不自动框选区域；没画外层区域 → 攻击判定/挂机/录像都没有可用画面；
- 脚本自行结束（垂直停机 / 缺屏幕坐标 / 未捕获异常）会发一条
  「脚本停止了」webhook；宿主「停止」/ F12 急停是进程级强杀，发不出去。
"""


import atexit
import ctypes
import json
import math
import os
import random
import shutil
import sys
import threading
import time
import traceback
from types import SimpleNamespace


# ---- 子进程输出编码兜底（打包版日志乱码） ---- #
# PyInstaller `--windowed` 下脚本子进程的 sys.stdout 取系统 ANSI 代码页
# （中文机 gbk、日文机 cp932、繁体机 cp950、英文机 cp1252），而主进程固定按
# UTF-8 解管道：中文变成替换符，英文/日文机还会 UnicodeEncodeError 导致整行丢失。
# 实测 PYTHONIOENCODING / PYTHONUTF8 在这种进程里不生效，所以脚本一加载就显式
# 把标准流改回 UTF-8。新版宿主自己也做了同样的事；保留这段是为了「只替换 .py
# 文件、不重新打包」也能让旧版 exe 的日志恢复可读。
try:
    for _stream in (sys.stdout, sys.stderr):
        if _stream is not None and hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# 成像依赖（jc 触发录像用）：缺失时跳过录像，不影响提醒与挂机
try:
    import cv2
    import numpy as np
except Exception:          # 打包环境裁剪或库损坏都走这里
    cv2 = None
    np = None
_IMAGING_OK = bool(cv2 is not None and np is not None)
# 脚本启动时刻：补跳（跳跃走位）在启动缓冲期内一律不执行，避免首帧识别抖动乱跳
_SCRIPT_START_AT = time.monotonic()

# 全图巡路 · 阶段1 的影子定位模块（缺失时不影响任何老逻辑）
# 脚本是被宿主以 exec 方式跑在命名空间里的，sys.path 里没有脚本所在目录，
# 直接 import 会静默失败（表现为日志「影子模块未启用/不可用」），所以先补路径。
try:
    _HERE_DIR = os.path.dirname(os.path.abspath(__file__))
    if _HERE_DIR and _HERE_DIR not in sys.path:
        sys.path.insert(0, _HERE_DIR)
    from fullmap_locator import ShadowLocator, direction_from_state
except Exception:      # noqa: BLE001 - 模块缺失/语法错误都不应拖垮挂机
    ShadowLocator = None
    direction_from_state = None

# ==================== CONFIG（中文注释，按需修改） ==================== #
CONFIG = {
    # ---- 总开关 ----
    # 默认 True = 攻击判定、平台挂机、全图巡路、抑制攻击键、定时按键全部启用；
    # jc 检测 / 提醒 / 录像独立于此开关，照常运行。
    # 改成 False 则只保留 jc，不攻击、不移动、不注入任何按键（原有实现保留）。
    "normal_enable": True,

    # ---- 日志 ----
    # False = 精简日志：只保留「黄菱形 / realme」两条主线、jc 结果弹窗的命中/未命中、
    # 必要的异常与启动提示；移动、按键、录像、webhook 等诊断日志静默。
    # 排查问题时改成 True 可恢复全部诊断日志。
    "log_verbose": False,

    # ---- realme 静止看门狗 ----
    # 小地图上主角色连续 realme_still_stop_s 秒几乎没移动（与基准点距离始终
    # 小于 realme_still_move_px），视为挂机卡死：脚本自行停止并发「脚本停止了」。
    # 小地图丢帧（拿不到黄菱形）不累计，避免识别丢失被误判成“没移动”。
    # 若挂机方式本身是长期站桩打怪（原地不动），请把阈值调大或设 0 关闭。
    "realme_still_stop_s": 120.0,
    "realme_still_move_px": 1.5,

    # ---- 目标与检测 ----
    "realme_id": "Sakalili",    # 角色ID：用于名字牌模板匹配（辅助加分，需在宿主界面"学习名字模板"）
    "realme_hat_enabled": True, # 帽子局部模板/颜色辅助；只加分，未配置时自动跳过
    "realme_hat_hsv": [],       # 宿主画面取色或预设得到 [H,S,V]，H=0~179
    "realme_star_enabled": True, # 头顶金色五角星辅助；只加分不扣分
    # ---- 挂机检测（小地图纯 CV）与攻击判定 ----
    "min_conf": 0.50,           # 置信度阈值，低于它的框忽略（单帧误判的来源，宁严勿宽）
    "max_age_ms": 600,          # 最大结果年龄：超过这个毫秒数的识别帧当作过期
    "anchor_pick": "nearest",   # 多个 T 时：nearest=离 me 最近；conf=置信度最高
    "anchor_lock_px": 12,       # 锚点锁定半径：上一帧的 T 在半径内就继续用它（nearest 模式）
                                # （按新模型 T 宽 27px 的 ~0.45 倍标定；旧值 160 对应 450px 宽的 T）
    "jump_limit_px": 24,        # 单帧中心位移超过它视为可疑帧（误判/跳变），本帧不驱动
                                # （按区域宽 100px 的 ~24%，与旧值 260/1024 同比例）
    "suspect_limit": 3,         # 连续可疑帧达到它：先松 Z 停手，等画面稳定
    "min_box_px": 2,            # 宽或高小于它的框视为噪声，直接忽略
                                # （新模型 me 宽 4.3px / 高 4.4px，p10≈3.5；旧值 8 会把 me 整个滤掉）
    "max_box_ratio": 0.95,      # 框面积超过识别区域的这个比例视为异常（多半是整屏误框）
    "hold_min_conf": 0.60,      # 要按 Z 时 me / T 的置信度下限，低于它只对齐不攻击
    "confirm_frames": 2,        # 首次按 Z 前需要连续满足条件的帧数（防单帧误判乱按）

    # ---- 水平闭环（按住式，不是点按） ----
    "deadband_px": 2,           # 死区：|T.x - me.x| <= 它就算水平到位
                                # （旧值 18 在 1024px 宽区域占 1.8%；新区域 100px 宽按同比例 → 2px，
                                #   且约等于 me 框宽 4.3px 的 0.45 倍）
    "recenter_px": 5,           # 到位后再次偏离超过它才重新微调（滞回，防抖）
                                # （旧值 45 = 2.5×死区，新值按同比例标定）
    "speed_px_per_sec": 7.0,    # 经验速度：按住方向键 1 秒，me 大约移动多少像素
                                # 真机 136×92 小地图实测 ≈6~7px/s（旧值 20 会让首次
                                # 按住时长偏短，多走很多小碎步）；运行中仍由实测修正
    "hold_first": 0.20,         # 首次按住时长的上限（秒）；偏差很小时按比例缩短
    "hold_min": 0.05,           # 单次按住时长下限（秒）
    "hold_max": 0.60,           # 单次按住时长上限（秒），防止一按就飞过头
    "hold_scale": 0.80,         # 时长折扣：剩余偏差 × 该系数再换算，留余量防过冲
    "hold_factor_min": 0.25,    # 实测「没缩小/反向」时，按住时长的额外收缩下限
    "observe_timeout": 0.6,     # 按一次后最多等多久的新识别结果
    "max_iterations": 40,       # 单轮微调最多按多少次
    "session_timeout": 25.0,    # 单轮微调总超时（秒）
    "stale_limit": 6,           # 连续拿不到新识别帧的上限，超过就停手

    # ---- 拟人化（me 的水平移动；默认开启，设 human_enabled=False 即回到旧行为） ----
    # 只改「怎么按方向键」，不改任何判定：误差、死区、垂直停机、丢失、跳变门
    # 全部仍用原始检测数据。关键约束：**一次纠偏就是一次连续按住，中间绝不松键**
    # （上一版拆 2~4 段碎步，实机看起来是一抖一抖，已废弃）；所有动作都 >= 60ms，
    # 不会出现「按 15ms 松 20ms 再按」的抽搐。
    "human_enabled": True,
    # 单次按住下限（毫秒）；更短的动作一律抬到这个值，绝不发 <60ms 的按键
    "human_min_press_ms": 60,
    # 静止（已居中按住 Z / 等待下一帧）时极低频的微调；朝目标方向推，绝不把自己推出死区
    "human_idle_micro": True,
    "human_idle_interval_s": (25.0, 60.0),  # 两次微调的间隔（秒，随机）
    "human_idle_hold_ms": (60, 80),         # 单次微调的按住时长（毫秒，>=60ms）
    # 拟人化·移动落点/起步/途中
    "human_move_target_jitter_px": (0.8, 2.0),  # 平台/走位目标的落点抖动
    "human_move_start_ms": (80, 240),           # 新目标起步反应延迟
    "human_move_microfix_prob": 0.15,           # 途中“看一眼”概率
    "human_move_microfix_ms": (60, 140),        # 途中停顿毫秒
    # 拟人化·攻击呼吸
    "human_attack_break_enabled": True,
    "human_attack_break_interval_s": (12.0, 35.0),
    "human_attack_break_prob": 0.5,
    "human_attack_break_s": (0.15, 0.45),
    # 拟人化·攻击停顿（挂在 human_enabled 下；关掉拟人化就全部退回零延迟）
    # 锁定新目标后，方向点按（或确认朝向对齐）到按住攻击键之间的反应延迟，
    # 模拟“确认目标→出手”的思考时间，只在首次锁定/换目标时触发一次。
    "human_attack_reaction_ms": (120, 320),
    # 巡逻走位进入攻击范围：松方向键到开始攻击之间的“站定”延迟，避免从走切到打太丝滑
    "human_attack_stand_ms": (120, 300),
    # 换目标犹豫：释放旧锁到锁定新锁之间的随机停顿，避免“秒切”像自动瞄准
    "human_attack_switch_ms": (120, 300),
    # 松攻击键的反应延迟：目标消失/出范围时晚一点松，模拟把这一下打完
    "human_attack_release_ms": (80, 220),
    # ---- 拟人化·全链路转身 ----
    # 朝向来源：优先当前按住的方向键，其次 realme 类别名后缀
    # （默认 realme_l=朝左 / realme_m=朝右 / realme_r=中间，可在主界面配置）。
    # 转身惯性：需要反向时，旧方向继续走这段随机时间再收脚（人还在移动，
    # 不是松键后站在原地等识别节拍），随后立刻转向，形成连续的转身过渡。
    "human_turn_follow_ms": (60, 160),
    # 换向枢轴：松旧方向键到按新方向键之间的间隔（毫秒，随机）。
    # 只保留极短的收脚/转向时间，不再叠加按识别帧计的站立等待；
    # 平台挂机、平台巡逻、休息点走位统一走 _press_dir 的这套过渡。
    "human_turn_windup_ms": (30, 90),
    # 换向过冲反按：换向时先在旧方向键上轻轻点一下再松，模拟人"回过神"
    # 的微动作。毫秒数即那次反按的按住时长；0 表示关。
    "human_turn_overshoot_tap_ms": 45,
    # 换向反按的触发概率：不是每次换向都反按，避免变成固定动作
    "human_turn_overshoot_prob": 0.3,
    # 攻击方向跟随的换向风阻（毫秒）：_attack_cycle 里预测点翻边时，
    # 先等这段右偏随机时间再点新方向键，避免机械地按固定节拍翻边。
    "human_atk_turn_windup_ms": (30, 90),
    # 方向点按的按住时长（毫秒，随机）：锁定目标补方向、攻击换向都用它。
    # 旧版固定 100~200ms，每次都要等完这一下才能出手，观感是「停一下再打」；
    # 现在缩短到 80~150ms，仍然每次不同，但衔接更顺、不像固定节拍。
    "human_tap_hold_ms": (80, 150),
    # 拟人化·右偏对数正态：人类按键/反应时长是右偏的（大量快动作 + 少量慢动作）。
    # 开启后：_rand_ms / 点按按住 / 定时键 全部右偏；四个定点节拍也按右偏采样。
    # 关闭时退回原来的均匀分布与固定值（0.3s / 0.8s / 0.8s / 0.45s）。
    "human_lognorm_enabled": True,
    # ---- 键盘节奏层（默认全部关闭；开启后仍单链路单次采样，只做调制/选型）----
    "human_rhythm_enabled": False,       # 1/f 节奏慢漂移：全局节奏因子缓慢起伏
    "human_rhythm_tau_s": 30.0,          # 漂移时间常数（秒，越大越慢）
    "human_rhythm_range": (0.80, 1.25),  # 节奏因子波动范围（乘在时长均值上）
    "human_burst_enabled": False,        # 爆发-停顿：连续 N 次操作后插入长停顿
    "human_burst_n": (3, 8),             # 爆发期操作次数（右偏）
    "human_burst_pause_s": (0.5, 3.0),   # 长停顿时长（秒，右偏）
    "human_burst_prob": 0.65,            # 到爆发终点时触发长停顿的概率
    "human_exgauss_enabled": False,      # 反应时 ex-Gaussian（高斯主体+指数长尾）
    "human_hick_enabled": False,         # Hick 律：换目标犹豫随候选怪数对数增长
    "human_hick_a_s": 0.12,              # 基准决策时长（秒）
    "human_hick_b_s": 0.06,              # 每 log2(n+1) 增量（秒）
    "human_release_jitter_ms": 0,        # 松键时点固有抖动（0=关闭；或 (10,30) 区间）
    "human_combo_gap_ms": 0,             # 组合键内时差（0=关闭；瞬移 gap 与此取 max）

    # ---- 垂直判定（只判定，不驱动；不满足即结束脚本） ----
    # me 的底边 <= 任意一个 T 的顶边 + 容差 视为「me 在某个 T 上方」。
    # 0 = 必须完全不重叠；正值放宽（允许 me 底边低于 T 顶边这么多像素）。
    # 9px ≈ 新模型 me 框高 4.4px 的 2 倍（旧值 150 对应旧 me 框高 74px 的 2.03 倍）。
    "vertical_tolerance_px": 9,
    # 容忍帧数：连续多少帧不满足垂直条件才结束脚本。
    # 1 = 第一帧不满足就停（默认，推荐）；2~3 可吸收单帧检测抖动。
    # 只统计「新的识别帧」，同一帧重复读到不会重复计数；主循环 8Hz 约 0.1s/帧。
    "vertical_fail_frames": 1,

    # ---- 攻击判定（realme 攻击范围 + monster*） ----
    # realme 框按 上/下/左/右 像素外扩得到攻击范围，范围内出现任意 monster 才允许按攻击键。
    # monster 按「类名前缀」匹配：monster、monster1、monster2… 全部算 monster；
    # 前缀可在宿主「按键与攻击」里改（落 key_config.json，与宿主同一份配置）。
    "monster_prefix": "monster",  # 攻击目标类别前缀（大小写不敏感）
    # 主角色类别名（界面可改）。识别改为模糊匹配：类别名中只要包含 realme 就算主角色
    # （realme / realme_l / realme_r / realme_m 都认）；后缀只用于区分朝向，不影响识别。
    "realme_name": "realme",
    # realme 后缀朝向的有效期（秒）：超过后不再拿旧朝向导决策，只信当前按住的方向键。
    "realme_facing_ttl_s": 1.5,
    # 后缀朝向可在主界面配置；none 表示该后缀不提供朝向信息。
    "realme_facing_l": "left",
    "realme_facing_m": "right",
    "realme_facing_r": "middle",
    "attack_range_px": {"up": 140, "down": 140, "forward": 240},
    "attack_behind_x": 40,             # 02 §6.1 单向技能身后残留判定
    "attack_rear_box_enabled": True,    # 后盒内目标允许转身后攻击，优先级低于正前目标
    # 攻击命中面积门槛：怪框与攻击盒相交面积 ≥ 怪框面积的该比例才算命中；
    # 0=旧行为（边界擦碰即命中）。默认 0.10 只滤掉贴边擦碰，减少空挥。
    "attack_hit_min_overlap": 0.0,
    "attack_skirmish_enabled": False,   # 仅远程职业开启；近战默认禁退，待职业配置
    "attack_skirmish_distance_px": 60,
    "attack_facing_lock_s": 0.45,       # 02 §5 攻击动作保护锁
    "attack_observation_max_age_ms": 500,
    "attack_track_max_age_ms": 420,
    "attack_observation_max_misses": 2,
    "monster_tracker_buffer_ms": 120,
    "monster_tracker_assoc_px": 65.0,
    "attack_lock_hold_s": 0.15,         # 03 §7.2 Hold Latch
    # ---- 寻怪优化（默认全开；任一项关掉即退回原有行为） ----
    # 锁定迟滞：锁定期间本帧最近的怪不是锁定那只时，只有明显更近才换目标
    "attack_lock_hysteresis": True,
    "attack_switch_margin": 0.4,       # 新目标需近 40% 以上才换（clamp 0..0.9）
    # 速度预测：按锁定目标最近几帧中心估计速度，提前量用于判左右/算距离
    "attack_predict_enabled": True,
    "attack_predict_frames": 3,        # 参与估速的历史帧数
    "attack_predict_lead_s": (0.06, 0.16),  # 预测提前量（秒，每次锁定随机）
    # 攻击朝向死区：目标中心与 realme 中心的水平差在死区内时不翻边补方向，
    # 避免检测抖动几像素就左右各点一下方向键造成的来回抽动。
    "attack_facing_deadband_px": 12,
    # 纵向判定：怪物与 realme 的纵向差超过阈值时不空挥，先跳跃走位
    "attack_vertical_enabled": True,
    "attack_dy_max_px": 45,            # 纵向差阈值（屏幕像素）
    "attack_vertical_jump_s": 0.8,     # 纵向走位补跳的最小间隔（秒）
    # 打不到退避：同一目标持续攻击太久没消失 → 释放并短时拉黑该位置
    "attack_giveup_enabled": True,
    "attack_giveup_s": (3.0, 7.0),     # 同一目标最多连续攻击多少秒（每次锁定随机）
    "attack_retreat_s": (1.5, 3.5),    # 拉黑时长（秒，每次随机）
    "attack_retreat_match_px": 40,     # 与黑名单框中心距离小于它视为同一位置
    # 范围缓冲带：进入用完整 ATTACK_RANGE，保持锁定时范围四周内缩，防边界抖动。
    # 默认关闭：实测目标只要落在「完整范围」与「内缩小框」之间的窄带里，
    # 锁定一帧后就会松开并进入 0.8s 冷却，且巡逻入口仍认为有怪 → 原地站桩。
    # 需要旧行为时把这里改回 True（代码保留）。
    "attack_band_enabled": False,
    "attack_keep_margin_px": 30,       # 保持锁定时各边内缩像素
    "attack_band_block_s": 0.8,        # 越出保持小框后，同一目标暂不重锁的冷却（秒）
    # realme 攻击判定置信度：攻击阶段可比通用 min_conf(0.50) 更宽。
    # 审计 C1（2026-12-19）：实测检出率 45%、conf min 0.27、最大连续丢帧 27，
    # 低置信框是攻击盒边缘抖动/接管切换的主因之一；0.30→0.35 配合 zoom 放大区
    # （其框置信度更高）只滤噪声、不误伤主角。
    "realme_attack_min_conf": 0.25,
    # realme 丢失兜底：平台中心锚点 + 最后一次检出位置记忆
    "realme_fallback_enabled": True,
    # 记忆有效期（秒）。菱形反推开启后记忆会被黄点位移驱动平移，
    # 「过期」不再是主要失效原因，因此从 2.5s 放宽到 6s。
    "realme_memory_ttl_s": 6.0,
    # 黄菱形相对记录点位移超过它 → 锚点/记忆作废。
    # 开启菱形反推后位置会跟着黄点平移，允许更大位移（24 小地图像素≈跑动 1~2 秒）。
    "realme_memory_max_me_px": 24.0,
    # 滞回：避免 realme 框在阈值边缘抖动时相邻帧反复切换「真值 ↔ 兜底」。
    # 进入兜底要连续 N 个识别帧都没有合格框；恢复真值要连续 N 个识别帧都检出。
    "realme_switch_enter_frames": 3,
    "realme_switch_exit_frames": 1,
    # 跨帧续接：真值状态下的短暂空档继续沿用上一次真值框，不切来源、不打日志；
    # 上限 5 个识别帧（5FPS≈1s），且黄菱形位移必须 ≤ realme_memory_max_me_px(8px)，
    # 超过才真正切锚点/记忆兜底；enter=3 仍是没有续接条件时的最终切换边界。
    "realme_hold_frames": 5,
    # 第二层：由黄菱形位移反推 realme 屏幕位置（相机跟随模式下关闭，防把锚点/兜底推飞）
    "realme_diamond_infer": False,
    # 菱形 1px 位移对应多少屏幕像素：0 = 用真值帧在线标定（推荐）；
    # >0 = 固定死。在线标定完成前用 realme_diamond_scale_fallback。
    "realme_diamond_scale": 0.0,
    # 兜底比例：1 小地图像素 ≈ 2^mag 世界像素（mag=4 → 16px），
    # 只用于「开机后还没攒够真值样本」的头几秒。
    "realme_diamond_scale_fallback": 16.0,

    # ---- 卷轴提醒（外层区域 YOLO 的 jz* 类别 → 企业微信） ----
    # 类名以 jz_prefix 开头都算卷轴：jz、jz10…；前缀与宿主共用 key_config.json，
    # 宿主会把 jz* 一起送进外层推理，脚本在这里按同一前缀再筛一次。
    # 同一段连续出现只提醒一次；两次提醒至少间隔 jz_alert_cooldown_s 秒；
    # 发送失败只记日志，不阻塞攻击/移动主循环。
    "jz_prefix": "jz",
    "jz_alert_enabled": True,
    "jz_alert_text": "出卷轴了！",
    "jz_alert_min_conf": 0.80,          # 判定为卷轴的最低置信度
    "jz_alert_cooldown_s": 30.0,        # 两次提醒的最小间隔（秒）

    # ---- 平滑与释放迟滞（抑制 Z 在阈值边缘反复松按） ----
    # 检测框每帧会飘几 px，误差在「释放阈值」附近来回穿越时，Z 会被反复松开/按下。
    # smooth_frames：用最近多少帧取中位数（1 = 不平滑；推荐 2~3，默认 3）。
    #   同一识别帧（seq 相同）只入窗一次；帧数不足时按已有帧算。
    #   只作用于 Z 的保持/释放判定和水平纠偏的误差；垂直停机、丢失告警仍用原始帧。
    # z_release_frames：松开 Z 需要连续多少帧满足「超出释放阈值 / monster 消失」。
    #   现在在 (1, 2) 里随机取：同一段释放过程只抽一次，避免机械地固定 2 帧。
    #   连续帧数达标后当帧立即抬键，不再额外等待；垂直停机不受这条影响。
    "smooth_frames": 2,
    "z_release_frames": (1, 2),

    # ---- 速度自适应（把"按住多久"从固定经验值改成在线估计） ----
    # 每次按键后按「实测缩短的像素 / 实际按住时长」更新 speed_est，
    # 用 alpha 做指数平滑；实测值偏离先验 3 倍以上时按边界夹住，防止异常帧带偏。
    "speed_adapt": True,
    "speed_alpha": 0.35,

    # ---- 结果停滞看门狗 ----
    # 识别线程停了 / 卡住时 seq 不再变化，此时不能再按任何键：超过这个秒数就松 Z 停手。
    "stale_seconds": 3.0,

    # ---- 攻击键 ----
    "attack_key": "z",          # 界面可改；移动阶段随机点按 / 条件满足后持续按住
    # 群攻开关：勾选后，攻击范围内 ≥2 只 monster 用群体攻击键；
    # 不勾选或只有 1 只时仍按普通攻击键（= 单体攻击）。
    "group_attack_enabled": False,
    "group_attack_key": "x",    # 群体攻击键（范围技能键），界面可改
    "group_attack_range": 250,  # 群攻范围像素，仅 group_attack_enabled=True 时生效
    "group_attack_direction": "both",  # 群攻方向：forward=只向前方（跟随 realme 朝向）；both=两边都攻击
    "z_release_extra_px": 3,    # 松 Z 相对死区的额外余量，避免边界反复按下/松开
                                # （旧值 30 = 1.67×死区；新值按同比例 3px，即释放线 2+3=5px）

    # ---- 挂机模式（平台巡逻 / 双层挂机 / 全图巡路）与移动 ----
    "grind_mode": "platform_patrol",   # platform_patrol=平台巡逻；dual_layer=双层挂机；multi_layer=多层挂机；patrol=全图巡路（第二阶段）
    "jump_key": "c",            # 卡住时补跳一下
    "teleport_key": "g",        # 瞬移/回城键（巡路阶段使用）
    "loot_enabled": False,      # 自动拾取总开关（界面「按键」页可改）
    "loot_key": "z",            # 拾取掉落物按键（界面「按键」页可改）
    # ---- 自动吃药：宿主 OCR 识别血条/蓝条 → 低于比例按加血/加蓝键 ----
    "potion_enabled": False,    # 总开关：界面「启用自动吃药」勾选后为 True
    "heal_key": "1",            # 加血键（界面「按键」页可改）
    "mana_key": "2",            # 加蓝键
    "hp_potion_pct": 0,         # 血量低于该百分比时按加血键；0=关闭
    "mp_potion_pct": 0,         # 蓝量低于该百分比时按加蓝键；0=关闭
    "potion_cooldown_s": 1.0,   # 同类药两次触发的最小间隔（秒）
    "potion_state_max_age_s": 3.0,  # 宿主 OCR 状态超过该秒数视为过期，不按
    "tolerance_px": 12,         # 平台中心容错半径（小地图像素，界面可改）

    # ---- 全图巡路 · 阶段1（影子定位：只观察，不发任何按键）----
    "fullmap_shadow": True,             # 影子定位总开关；False 时巡路保持松键待机
    "fullmap_keys_enabled": False,      # 阶段1 硬性为 False：巡路不得注入按键
    "fullmap_filter_enabled": False,    # 区间卡尔曼是否参与决策（阶段1 只输出日志）
    "fullmap_log_hz": 1.0,              # 影子日志输出频率（Hz）；内容无变化时不输出
    # 以下常数由 tools/fit_fullmap_calib.py v2 在 2026-12-14 重新拟合
    # （输入 fullmap_calib.csv，1827 行 / 4 段，整段轨迹最小二乘，残差 0.38px）。
    # 单位统一为「小地图像素」，与 fullmap_locator 的输入（cx/cy）同域。
    "fullmap_mm_step_px": 1.0,          # 观测量化步长（实测台阶中位 1.0px，p90 1.27）
    "fullmap_vmax_px_s": 7.8,           # 实测速度上限（小地图像素/秒；不确定区间 7.75~7.93）
    "fullmap_speed_pct": 100.0,         # 仅在没有 vmax 覆盖值时生效
    # 注意：这两个值是「等效加速度」，不是纯物理加速度。物理换算应为
    # 1500/16²≈5.86、900/256≈3.52（加速度按长度平方缩放），但真实响应含
    # fullmap_on_delay_s=0.24s 的按键延迟 + 1px 量化，2026-12-15 用真实方向标签
    # 回放拟合（目标=预测越出观测区间的 clamp 率）证明 93.75/56.25/32.5 最优
    # （clamp 30.9%），套物理值反而 61.9%。不要再按物理换算值往下调。
    "fullmap_push_accel": 93.75,
    # 注意：松键后不是"惯性滑行"，而是按键事件延迟——位置仍按原速前进约 3px，
    # 然后突然完全静止（实测无渐减速段）。因此这里的减速度是"等效折算值"
    # （= vmax / 松键延迟），规划端请用下面的刹车距离，不要套匀减速公式。
    "fullmap_drag_accel": 56.25,        # 等效减速度，依据见上；规划刹车仍用下面的实测 brake_px
    "fullmap_on_delay_s": 0.24,         # 起步延迟：按下方向键到开始移动（秒）
    "fullmap_brake_px": 3.1,            # 刹车距离：松键后仍会前进的距离（小地图像素）
    # ---- 全图巡路 · 地图元数据：用来把画布坐标换成真实世界坐标 ----
    # 两者都可留空；main_window._load_map_meta 会依次尝试：
    #   1) fullmap_map_json 显式 JSON 路径（优先）
    #   2) fullmap_map_id 在 outputs/maps/<id>.json 查找
    # 任意一项命中且 JSON 含 minimap 段，就自动输出 world_x/world_y。
    "fullmap_map_json": "",
    "fullmap_map_id": "",                # 例如 "101040003"
    # 阶段3 自动巡路总开关：True 时按拓扑图注入按键（默认关，需人工确认环境安全）
    "fullmap_autopilot": True,           # 【测试中】阶段3 开关，默认应为 False
    # 全图巡路下的「攻击/聚怪接管」开关。
    # 关闭时 P8 战斗大脑完全不参与决策，状态机每帧连续推进；
    # 需要边巡路边打怪时再改 True（代码保留，行为不变）。
    "fullmap_combat_enabled": True,
    # 全图巡路 · 视野怪多优先开关（默认 False；支持主界面勾选实时热切换）
    "fullmap_prefer_most_mobs": False,
    # 全图巡路 · 单点跳抓专项测试：True 时只做「当前平台找绳 → 走到起跳点 →
    # 跳抓 → 记录成败」，跳过巡逻拓扑/战斗/爬梯/瞬移；结果追加到
    # outputs/fullmap_jump_test.csv。跑通后再关闭测试其他环节。
    "fullmap_jump_test": False,
    # 全图巡路 · 跳抓反解参数测试：True 时只做四类跳（原地跳 / 方向+跳 / 助跑跳 /
    # 空中按方向）重新实测反解用的常数（VY0/G、A_PUSH/V_MAX、延迟），不找绳不抓绳；
    # 采样写 outputs/fullmap_jump_param.csv，离线拟合 outputs/tools/fit_fullmap_jump_param.py。
    # 与 fullmap_jump_test 互斥（同时 True 时只跑参数测试），测完改回 False。
    "fullmap_jump_param_test": False,
    # VERIFY 只等待 0.2~0.4s 的目标平台/Y/动作证据，不再用 3.5s 静默落地超时。
    "fullmap_verify_window": 0.30,
    "fullmap_verify_y_tol": 60.0,        # 世界 px；文档无精确容差，待真机标定
    # 落地/到台续跑（#1）：ARRIVED 后 0.8s 窗口内「从静止起步」用短反应延迟，
    # 不再每次落地都站 80~240ms 的 human_move_start_ms（新任务起步仍用完整延迟）。
    "fullmap_resume_start_ms": (20, 80),
    # 动态/不可信平台排除：同一平台累计动作失败达到阈值后（移动平台等拓扑里
    # 是静态节点、实际会动），暂时移出巡路目标池，N 秒后自动重试。
    "fullmap_dynamic_node_threshold": 6,
    "fullmap_dynamic_retry_s": 600.0,
    "fullmap_dwell_s": (0.0, 0.0),       # 用户要求取消平台驻留：到台直接遍历下一平台（原 (0.25,1.0) 短驻留保留为可配）
    "fullmap_roam_prob": 0.30,           # 到目标台无怪时顺路多走半段的概率（30%，中途过路台不触发，0=关闭）
    # 全图巡路 · 驻留点拟人化（A+B）：#19 起默认 "arrival_bias"（到达偏置随机驻留 + 前瞻下一动作站位）；
    # 改回 "center" 则退回平台几何中心。
    "fullmap_dwell_point_mode": "arrival_bias",
    "fullmap_dwell_bias_forward_px": (10.0, 40.0),   # A：落地后朝当前朝向小步偏移范围
    "fullmap_dwell_lookahead_gap_px": (15.0, 40.0),  # B：朝下一动作触发点靠近，提前停下余量
    "fullmap_dwell_danger_radius_px": 18.0,          # 梯绳/传送门/下跳触发点排除半径
    "fullmap_dwell_repeat_shift_px": 20.0,           # 同平台重复访问最小错位
    "fullmap_dwell_stay_prob": 0.30,                 # A+：原地驻留概率（落点安全且去重不冲突时）
    # 攻击中断/战斗结束后的拟人化观察停顿：实测 0.35s 冷却太短，驻留=0 时
    # EXECUTE 高达 46~60 次/分钟、转身 12 次/30s 的抽搐式折返；人被打断会先停一下。
    # 2026-12-20：用户要求去掉打怪后的观察时间 → (0,0) 完全不等（含 0.35s 冷却下限）。
    "fullmap_interrupt_observe_s": (0.0, 0.0),
    # ---- P8 智能战斗大脑（世界坐标；屏幕像素→世界像素比例待职业/分辨率标定）----
    "combat_brain_enabled": True,
    # 聚怪总开关：主界面「启用聚怪站位」勾选后才开启。
    # 控制所有模式的聚怪走位：平台巡逻/双层/多层的屏幕坐标聚怪、
    # 全图巡路阶段3的世界坐标聚怪都受它控制；关闭时怪一进范围就直接打。
    "group_enemy_enabled": False,
    # CombatBrain 的站位覆盖半径（双向技能攻击半径 R）：按设计方案 P8「R=240
    # 世界 px」，与攻击盒 forward=240 屏幕 px（比例 1.0）同口径。
    "combat_skill_radius_world_px": 240.0,
    "combat_screen_to_world": 1.0,
    "combat_edge_margin_world_px": 25.0,
    "combat_center_bias": 0.35,
    "combat_arrive_tol_world_px": 18.0,
    "combat_screen_arrive_tol_px": 18.0,
    "combat_clear_confirm_s": 0.25,
    "combat_camp_delay_s": 1.0,
    "combat_early_return_step_world_px": 120.0,
    "combat_heat_half_life_s": 45.0,
    "combat_teleport_max_distance_world_px": 180.0,
    # 视野盲区判据：只有整段平台 x 都落入识别区视野内，candidate_list 为空
    # 才允许判「清场」。屏幕外平台段上的怪 YOLO 看不到，判清场会误触发
    # L3 折返/L4 蹲点（把角色送向盲区怪群）。margin 是视野两端的屏幕像素余量。
    "combat_visible_check_enabled": True,
    "combat_visible_margin_px": 20.0,
    # 接管/交还迟滞（时间窗，2026-12-20）：原来 has 要连续命中 0.4s 才接管、走位要
    # 连续命中 0.35s 才让行——走位经过怪时往往不到 0.4s 就出盒，永远不接管（有怪在
    # 攻击范围也一直巡路）。用户口径：「在攻击范围内就打」→ hold 全部设 0（has 命中
    # 当帧立即接管/让行）；交还仍保留 combat_release_clear_s=1.5s 迟滞防 realme 丢帧抖动。
    "combat_takeover_hold_s": 0.0,
    "combat_release_clear_s": 0.25,
    "combat_yield_clear_frames": 3,      # 兼容旧配置（不再参与判定）
    # FSM 走位中断的确认时长：0 = 攻击盒一命中就当帧打断走位让行攻击
    "combat_interrupt_hold_s": 0.0,
    # scale 在线校准（默认关）：用黄点位移（×2^mag→世界px）与 realme 屏幕位移
    # 的比值低通估计屏幕→世界比例，替代固定 combat_screen_to_world。
    # 标定不准时站位/聚怪会整体偏移；开启后样本足够才接管，仍在 [0.3, 3.0] 内。
    "combat_scale_online_enabled": False,
    "combat_scale_alpha": 0.10,          # 低通系数（越小越稳）
    "combat_scale_min_samples": 6,       # 最少有效样本数才接管
    # ---- 全图巡路 · 攻击间隙随机鼠标 ----
    # 只在战斗接管且没按住攻击键的间隙推进（拟人化歇口气/换目标/纵向走位），
    # 按住攻击键期间光标不动，避免干扰攻击判定与走位。
    "attack_mouse_enabled": True,             # 总开关
    "attack_mouse_jitter_px": (1.0, 4.0),     # 原地微抖幅度（默认动作）
    "attack_mouse_wander_px": (20.0, 90.0),   # 低概率游走距离
    "attack_mouse_wander_prob": 0.15,         # 每次动作选「游走」而不是微抖的概率
    # 两次随机鼠标动作之间的间隔：实测 0.6~2.5s 时 30s 窗口 12~24 次动作、26% 窗口
    # 均距≤2px 纯微抖——频率过高可识别；真人挂机打怪鼠标大部分时间不动，调低频率。
    "attack_mouse_gap_s": (3.0, 12.0),
    "attack_mouse_region_only": True,         # 落点限制在识别区内
    "attack_mouse_move_timeout_s": 1.2,       # 单次移动超时（未到位也记录落点）
    "attack_mouse_stat_s": 30.0,              # 统计汇总日志周期
    "fullmap_calib_csv": "fullmap_calib.csv",  # 标定采样文件（相对 outputs/）
    # 日常挂机默认不持续追加写盘 fullmap_calib.csv / fullmap_air_calib.csv，
    # 避免长时间运行文件无限增长；开启 fullmap_calib_walk 或手动改 True 时才落盘。
    "fullmap_calib_record": False,
    "fullmap_calib_max_bytes": 20 * 1024 * 1024,
    "fullmap_verbose_log": False,
    # ---- 全图巡路 · 标定步：脚本自己走一趟，采带真实方向标签的加速度样本 ----
    # 只在一进入全图巡路时走一轮，走完自动停手并置 done，不会反复走动。
    # 挑平地、无怪、不靠墙的时候再开；走的过程中按 F12 急停会立刻松键。
    # 默认关闭：标定样本已存在 fullmap_calib.csv，每次开脚本重走 32 秒没有收益；
    # 需要重新采样（换图/换角色速度）时手动改 True。
    "fullmap_calib_walk": False,
    # 每段 4s：足够看到「加速→匀速→（松键）减速」完整过程；停 1.5s 确认停稳。
    # 走两轮（右/左/右/左），抗中途小地图丢帧，凑够 4 段加速 + 4 段减速样本。
    # 每段 8 秒：4 秒标定时黄点只走了 13 小地图像素，太短无法判断画布是否滚动，
    # 加长到 2 倍以覆盖更长的横向行程（卷轴验证用，验证完可改回 4/4/3/3）。
    "fullmap_calib_walk_plan": (
        ("right", 8.0), ("pause", 1.5),
        ("left", 8.0), ("pause", 1.5),
        ("right", 8.0), ("pause", 1.5),
        ("left", 8.0), ("pause", 1.5),
    ),
    # ---- 全图巡路 · 阶段2（只读对照：卡尔曼 vs 原始量化观测）----
    "fullmap_stat_s": 10.0,             # 对照汇总日志间隔（秒）
    "patrol_range_w_px": 600,   # 平台巡逻寻怪长方形：水平总宽（屏幕像素，中心=realme）
    "patrol_range_h_px": 600,   # 平台巡逻寻怪长方形：垂直总高（屏幕像素，中心=realme）
    # ---- 双层挂机（绳子 + 安全区）----
    # rope_line / safe_zones 由宿主通过 minimap_state.settings 传入，这里只做运行参数
    "dual_layer_rope_arrive_px": 4.0,     # 到达绳子附近即触发跳跃切换（小地图像素）：
                                          # 离绳 X 差 <=4px 才允许进入抓绳阶段（太大起跳会偏）
    "dual_layer_rope_y_tolerance": 4.0,   # 判断 realme 在线"上/下"时与绳子 Y 的容差（小地图像素）
    "dual_layer_y_stable_frames": 3,       # 连续多少帧 Y 不变才算稳定，结束本层
    "dual_layer_y_stable_window_s": (0.25, 0.4),  # 观察 Y 稳定的最短时间窗（秒，达到容差即可放行，不再固定 0.6s）
    "dual_layer_jump_cooldown_s": (0.35, 0.55),  # 每次跳跃之间的随机冷却（秒）
    "dual_layer_grab_settle_s": 0.6,       # 起跳后观察多久再判定是否真抓住绳子（过滤跳跃抛物线假抓绳）
    "dual_layer_obs_lag_s": 0.115,         # 小地图/识别链路观测滞后：抓绳时按速度预测补偿
    # --- 起跳甜点（新逻辑，替换旧的 jump_align_px + grab_align_px）---
    # 改：起跳点必须是【已对齐绳子的位置】(|err|<=sweet_max)，跳起来 X 就在绳上，
    # 才能满足 climbing 判定锁绳；4~6px 起跳时 X 差太大、静止跳又不横移，必然抓不住
    # （实测：4~6px 起跳 0 次抓住，x_ok 恒为 0）。
    "dual_layer_jump_sweet_min_px": 0.0,    # [废弃] 不再使用（旧"太近要远离"逻辑已删）
    "dual_layer_jump_sweet_max_px": 0.6,    # 对齐区上界：|err|<=该值才起跳。日志实测：err=-0.3 能上绳，
                                            # err=-1.2 原地跳上不去 → 必须贴到 0.6px 内才起跳
    # 起跳阈值按"游戏世界像素"换算（不同地图小地图倍率不同，不能死记小地图像素）：
    # 1 小地图像素 = 2^mag 世界像素；mag=4 → 1px≈16 世界px
    "dual_layer_minimap_mag": 4,            # 小地图倍率 mag（mag=3 → 1px≈8 世界px）
    "dual_layer_grab_world_px": 12.5,       # 原地跳半宽（世界像素）：mag4 → 0.78px（≈0.8）
    "dual_layer_jump_dir_world_px": 56,     # 方向跳半宽（世界像素）：mag4 → 3.5px；
                                            # 预测偏差 0.8~3.5px 时带方向起跳
    "dual_layer_grab_world_rise_px": 40,    # 锁绳所需上升量（世界像素）：实测单跳约 48 世界px，
                                            # 取 40（约 83%）；mag4 → 2.5 小地图像素，mag3 → 5.0
    "dual_layer_jump_lag_s": 0.115,         # 传输延迟补偿（秒，实测 0.10~0.12）
    "dual_layer_climb_x_jump_world_px": 40, # 爬绳中被撞下绳的 X 突变阈值（世界像素）：
                                            # 正常爬绳 X 几乎不动，单帧横移超过它即松开上键；
                                            # mag4 → 2.5 小地图像素
    "dual_layer_jump_sweet_timeout_s": 1.5, # 强制跳兜底：在对齐区外停留超过该时长，硬跳一次
    # --- 起跳方向门控（A+B+C）：防止"朝远离绳方向起跳"导致跳错方向 ---
    # 日志统计：旧逻辑 61 次甜区起跳里 39 次(64%) vx 指向远离绳 —— 是因为
    # |err|<4 时按"远离绳"方向键退出，一进甜区就立刻跳，带着外冲惯性飞离。
    "dual_layer_sweet_hysteresis_px": 0.3,  # 对齐区边界滞回(px)：窄对齐区只能用小滞回，否则等效
                                            # 容差被放大（0.6+0.3=0.9），又回到贴不上的问题
    "dual_layer_jump_vx_tol_px_s": 2.5,     # 起跳允许的最大背离速度：|vx|<=该值 或 vx 朝绳才跳，
                                            # 仍在朝远离绳方向高速移动时不起跳（方向门控）
    "dual_layer_jump_settle_s": 0.15,       # 甜区内松手静置时长：松手至少这么久(让惯性衰减)才跳
    "dual_layer_jump_force_settle_s": 0.3,  # 超时兜底硬跳前的最短松手刹车时长：高速背离时先松手
                                            # 至少这么久再硬跳，避免超时兜底也朝反方向跳
    # --- 旧对齐参数（仍保留但新逻辑不再引用；需回退时可切回）---
    "dual_layer_jump_align_px": 2.0,        # [废弃] 旧：|误差|<=2.0 才跳
    "dual_layer_grab_align_px": 0.1,        # [废弃] 旧：|误差|<=0.1 松手
    "dual_layer_grab_rise_px": 4.0,        # [废弃] 旧固定小地图像素阈值；现已改按世界像素换算
                                           # （dual_layer_grab_world_rise_px / 2^mag）
    # 锁绳要求的"Y 上升连续帧数"：日志实测跳跃滞空在绳区只停 1~2 帧（rose_n 最大 2/3），
    # 要求 3 帧物理上到不了 → 永远锁不上、落回地面原地跳。降到 2 让绳底 2 帧能锁，
    # 误锁由 grab_settle(0.6s) + dismount_grace(1s) 双重兜底自动纠正。
    "dual_layer_grab_rose_frames": 2,
    "dual_layer_climb_x_tol_px": 3.0,      # 绳锚定带（SKILL: abs(rope.x - wx) <= step_x）：
                                            # 已落在绳段内且 X 误差 <= 该值时，判定用的 X 误差锚成 0，
                                            # 不让 ±1px 视觉抖动打断“在绳上”的连续帧计数；
                                            # 超出该带仍只算几何在绳段内，要按方向纠偏
    "dual_layer_grab_timeout_s": (3.0, 6.0),  # 抓绳超时：多久没上升就放弃回 IDLE（每次随机）
    # 双层挂机水平换向的枢轴间隔（毫秒）：旧方向收脚后到按新方向的间隔；
    # 拟人化开启时会先额外保持旧方向 human_turn_follow_ms，形成连续转身。
    "dual_layer_direction_change_gap_ms": (30, 60),
    "dual_layer_rope_line": None,          # 运行时由 settings 注入：{"p1": [...], "p2": [...], "zone_w": N, "zone_h": N}
    "dual_layer_rope_lines": None,         # 运行时由 settings 注入：绳子列表（多根，新格式）
    "dual_layer_teleport_points": None,    # 运行时由 settings 注入：瞬移点列表 [{"x","y"}, ...]（小地图局部坐标）
    "dual_layer_drop_points": None,        # 运行时由 settings 注入：下跳点列表 [{"x","y"}, ...]（上层→下层用）
    "dual_layer_safe_zones": None,         # 运行时由 settings 注入：[{"x,y,w,h,zone_w,zone_h}, ...]
    # ---- 双层挂机：瞬移点（下层→上层）与追怪瞬移 ----
    "dual_layer_tp_arrive_px": 6.0,        # 走到瞬移点的水平容差（小地图像素）
    "dual_layer_tp_wait_s": 1.0,           # 按完 上+瞬移 后等层变化的时限（秒）；需 > 判层 0.5s 稳定窗，原 0.6 会把成功误判失败
    "dual_layer_tp_tries": 2,              # 同一个瞬移点最多尝试次数
    "dual_layer_tp_block_s": (8.0, 18.0),  # 瞬移失败后该点拉黑时长（秒，每次随机）
    "dual_layer_tp_prefer_px": 3.0,        # 瞬移点与绳子距离差在该值内时优先瞬移点
    "dual_layer_chase_teleport": True,     # 寻怪过程中允许「方向键+瞬移键」接近
    # 接近瞬移点（水平距 ≤ nudge_zone_px）的微调节奏（默认 human_enabled 时生效）：
    # 原 12px 触发 + 间隔 100~180ms + 每次必按 = 节拍器碎步，现拉宽阈值/间隔并加跳过概率
    "dual_layer_tp_nudge_zone_px": 20.0,     # 触发微调的距离阈值（≥此值连续按住；<此值点按）
    "dual_layer_tp_nudge_interval_ms": (150, 500),  # 两次微调之间的间隔（右偏对数正态）
    "dual_layer_tp_nudge_skip_prob": 0.20,   # 有概率「懒得动」跳过这一拍
    "dual_layer_tp_nudge_hold_ms": (50, 120),  # 单次微调按住时长（右偏对数正态）
    # ---- 双层挂机：拟人化/防卡死（全部挂在 human_enabled 下，关闭后走固定值） ----
    "dual_layer_drop_max_jumps": 4,        # 上层原地「下+跳」最多连跳次数，超过就换落点
    "dual_layer_drop_pause_s": (0.45, 0.65),  # 两次下跳之间的落地停顿（秒，随机）
    "dual_layer_drop_shift_s": (0.6, 1.0), # 连跳失败后横向换落点的持续时间（秒，原 0.9~1.5）
    "dual_layer_drop_arrive_px": 6.0,      # 走到下跳点的水平容差（小地图像素）
    "dual_layer_drop_walk_timeout_s": 8.0, # 走向下跳点超时（秒），超时改原地 下+跳
    # 未配置下跳点时：站在绳子上「原地 下+跳」只会滑到绳中段，随后被判“仍在绳上”
    # 再爬上顶层，形成上下死循环（实机 4s 一轮）。开启后先横移离开绳子再跳。
    "dual_layer_drop_nowhere_off_rope": True,       # 总开关（关掉回退旧的原地跳）
    "dual_layer_drop_nowhere_rope_x_tol_px": 8.0,   # 判定“脚下有绳”的水平容差（小地图像素）
    "dual_layer_drop_nowhere_rope_y_pad_px": 3.0,   # 绳子 Y 区间上下放宽（小地图像素）
    "dual_layer_drop_nowhere_shift_max": 2,         # 最多横移离绳几次，超过回退原地跳防死锁
    # ---- 指针平滑（轻量版）：UM 跟随/预热/ESC 后点击共用一套连续移动 ----
    # 不再"一帧内瞬移到目标"，而是每个 tick 朝目标推进最多 pointer_step_max_px，
    # 新目标覆盖旧目标；点击前先走到位再点，保证轨迹连续且拟人化。
    "pointer_smooth_enabled": True,
    "pointer_step_max_px": 40.0,        # 每次 tick 最大位移（受主循环节奏限制）
    "pointer_arrive_px": 2.0,           # 到点判定基础值（屏幕像素）
    "pointer_arrive_jitter_px": 1.0,    # 到点阈值随机浮动 ±，实际夹到 [0.5, 4]
    "pointer_click_timeout_s": 0.6,     # 等到达的最长时间，超时仍点
    "pointer_click_timeout_jitter_s": 0.2,  # 超时随机浮动 ±
    # 速度模型：近目标减速、远目标加速，再叠 ±15% 随机，避免匀速
    "pointer_speed_min_px": 6.0,        # 近目标时的最小步长（缓停）
    "pointer_boost_px": 240.0,          # 剩余距离超过该值开始加速
    "pointer_boost_step_px": 80.0,      # 加速后的单 tick 上限
    # 轨迹形状：朝目标的朝向随机偏转（随剩余距离收敛），形成轻微弧线
    "pointer_curve_px": 14.0,           # 偏转强度（0=直线）
    "pointer_curve_retarget_px": 40.0,  # 目标跳动超过该值才重抽弧线方向
    # 静止微抖：到位后光标不会完全静止
    "pointer_jitter_px": 1.0,           # 微抖幅度（0=关闭）
    "pointer_jitter_ms": (90, 160),     # 微抖刷新间隔（区间右偏；旧标量仍兼容）
    # 宏观节奏（自 InputCore 指令级拟人化吸收进平滑层；平滑开启时内层直通，
    # 这些就是鼠标链路唯一的拟人来源，避免双层叠加互相打架）：
    "pointer_turn_windup_ms": (20, 60),     # 大幅换向枢轴停顿（右偏）
    "pointer_turn_min_dist_px": 40.0,       # 触发换向枢轴的最小剩余距离
    "pointer_micro_pause_prob": 0.08,       # 推进中插"手部微停顿"的概率
    "pointer_micro_pause_ms": (30, 80),     # 微停顿时长（右偏）
    "pointer_fast_overshoot_prob": 0.12,    # 高速接近时"刹车不及"越过目标的概率
    # 点击前随机微移，模拟按下时的指位变化
    "pointer_click_move_px": (1.0, 3.0),
    "pointer_first_move_near_px": (60, 150),  # 冷启动首次移动的滑入偏置距离
    "pointer_cursor_state_persist": True,     # 记录上次落点，跨进程续接
    "um_esc_click_random_move": True,   # ESC 后：在识别区内随机走一段再点
    "um_esc_click_move_px": (30, 120),  # ESC 后随机移动距离
    "um_esc_click_region_margin_px": 8.0,     # 距识别区边界留白
    "um_esc_click_random_tries": 8,     # 随机方向重试次数
    # 启动校准：脚本启动后第一次拿到 client_rect 时，向识别区内随机点发一次
    # 绝对移动（只移动不点击），把远端光标起点确定下来，之后全程连续。
    "pointer_calib_on_start": True,
    "pointer_calib_click": False,             # 校准是否顺便点一下（默认只移动）
    "pointer_calib_region_margin_px": 12.0,   # 校准点距识别区边界的留白
    # 预热点击：校准点/当前位置在识别区内随机走一段再点（关掉回退客户区中心）
    "um_prewarm_random": True,
    "um_prewarm_move_px": (40, 160),
    # 鼠标轨迹可视化：脚本运行时把实际指针路径写到 outputs/pointer_trail.json，
    # 主程序预览里用青色折线画出来（仅调试观察，不影响动作）。
    "pointer_trail_enabled": True,
    "pointer_trail_max_points": 400,
    "pointer_trail_flush_ms": 60,
    "dual_layer_drop_chain_px": 10.0,      # 落到另一个下跳点（水平误差）→ 继续下跳
    "dual_layer_drop_chain_py": 12.0,      # 落到另一个下跳点（垂直误差）→ 继续下跳
    "dual_layer_drop_chain_max": 3,        # 连续下跳次数上限，防配置错误导致死循环
    "dual_layer_rope_stall_s": (2.4, 4.0),  # 在绳上按住 up 但 Y 连续不动多久 → 判定爬绳无效（每次随机）
    "dual_layer_jump_diag_interval_s": 0.3,  # 起跳后 1s 内“跳后帧”诊断日志的最小间隔（秒）
    "dual_layer_rope_above_block_s": (12.0, 25.0),  # 人在绳顶之上（从下方抓不到）时拉黑该绳的时长（秒，每次随机）
    # === 多层挂机 ===
    "multi_layer_level_cluster_px": 8.0,   # 下跳点 Y 聚类容差（自动推导层级用）
    "multi_layer_switch_wait_s": 1.0,      # 当前层无怪多久后换层（秒）
    "multi_layer_max_transitions": 6,      # 20s 内连续换层上限，超过暂停 5s 防抖（只统计实际启动的换层）
    "multi_layer_no_route_recover_s": 10.0, # 连续多久选不到入口后清空黑名单并放宽层边界重试
    "multi_layer_still_recover_s": 45.0,   # 多层挂机静止多久先重置状态机并反向恢复，不立即停脚本
    "multi_layer_still_recover_max": 2,    # 静止看门狗最多自动恢复次数，超过才停止
    "multi_layer_rope_stall_recovers": 3,  # 姿态不变时最多重发 up 的次数，超过按爬绳失败处理
    "multi_layer_drop_block_s": (8.0, 15.0), # 下跳多次失败后该点拉黑时长，防止反复选同一点
    "multi_layer_min_switch_px": 6.0,      # 切层验证：Y 沿方向至少变化多少 px
    "multi_layer_drop_level_tol_py": 15.0, # 选下跳点时只选与当前 Y 相差不超过它的“本层”点
    "dual_layer_layer_confirm_frames": 3,  # 判层需要连续多少个新小地图帧一致（原 2，配合 0.5s 稳定窗）
    "dual_layer_tp_settle_ms": (120, 250), # 到达瞬移点后先等再按 上+瞬移（毫秒）
    "dual_layer_tp_y_warn_px": 15.0,       # 瞬移点 Y 与角色 Y 差超过该值：仅告警
    "dual_layer_tp_y_block_px": 30.0,      # 差超过该值才视为点画错并拉黑
    "dual_layer_tp_edge_margin_px": 40.0,  # 追怪瞬移要求的安全区余量（小地图像素）
    "dual_layer_idle_jitter": (0.8, 1.2),  # 无怪切层阈值随机系数
    "dual_layer_hesitate_s": (0.05, 0.2),  # 到点切层前的犹豫时间（秒）
    "dual_layer_switch_extra_prob": 0.15,  # 切层前额外“懒得动”概率
    "dual_layer_switch_extra_s": (0.4, 1.2),
    "dual_layer_post_switch_pause_s": (0.1, 0.3),  # 切层完成后先站一会
    "dual_layer_connector_random_prob": 0.2,       # 下跳点偶尔不选最近
    "dual_layer_tp_retry_long_prob": 0.2,          # 瞬移失败偶尔长等
    "dual_layer_tp_arrive_jitter_px": 2.0,         # 瞬移点落点抖动
    "dual_layer_tp_retreat_px": (5.0, 15.0),       # 瞬移失败先退再试
    "dual_layer_interrupt_layer_px": 50.0, # 切层途中忽略另一层怪物的纵向间隔（屏幕像素）
    "dual_layer_chase_out_of_rect": True,  # 寻怪矩形没目标时，继续追同层更远的怪
    "dual_layer_same_layer_dy_px": 55.0,   # 同层判定：纵向差上限（= attack_dy_max_px + 10）
    # ---- 双层挂机 超时/卡住/稳定 参数 ----
    "dual_layer_jump_timeout_s": (11.0, 19.0),  # JUMP_SWITCH 阶段超时（秒），超过强制回 IDLE（每次随机）
    "dual_layer_stuck_y_window_s": 1.0,    # 卡住检测时间窗：Y 在这个时间内没变化 → 补跳（原 1.5s）
    "dual_layer_stuck_y_min_px": 2.0,      # 卡住检测最小位移阈值（小地图像素）
    "dual_layer_align_timeout_s": 2.5,     # ALIGN 阶段超时（秒），超过强制结束（原 10s）
    "dual_layer_y_stable_tol_px": 2.5,    # ALIGN 阶段 Y 稳定判定阈值（放宽自 1.5px）
    "dual_layer_min_switch_px": 6.0,      # 切层完成所需的最小 Y 变化（判层已确认同层时优先）
    "dual_layer_idle_wait_s": 1.0,         # 切完层后原地待机等怪的时间（秒），超过才切另一侧
    # realme 完全不可用（连记忆都拿不到）时，无怪计时最多冻结这么久；超过后
    # 恢复累计，避免“不换层 + 不爬绳”叠加成永久静止（实测 10:26 停止）。
    "dual_layer_no_monster_freeze_max_s": 15.0,
    # 安全区边界余量：0 = 用画出来的真实边界，不提前回头
    "safe_zone_edge_margin_px": 2.0,
    "safe_zone_idle_edge_margin_px": 2.0,
    "safe_zone_edge_hysteresis_px": 4.0,
    "dual_layer_patrol_edge_margin_px": 2.0,  # 走位最多贴到边界内 2px
    "dual_layer_realme_missing_switch_s": (6.0, 10.0),  # realme 连续未检出（真值）多久强制换层（秒，每次随机）
    # 连续阈值之外的“累计丢帧”兜底：真值反复丢一下回一下时，连续阈值永远凑不满，
    # 改为在滑动窗口内累计丢失时长，达到阈值同样强制换层。
    "dual_layer_realme_missing_window_s": 30.0,  # 累计窗口（秒）
    "dual_layer_realme_missing_accum_s": 8.0,    # 窗口内累计丢失多少秒就强制换层
    # 平台巡逻瞬移接近：目标 monster 与 realme 的距离超过该值（屏幕像素）时，
    # 改用「方向键 + 瞬移键」接近；进入该距离内恢复原有走位。0=关闭。
    # 平台巡逻瞬移接近：总开关 + 距离阈值；关闭时完全退回普通走位
    "patrol_teleport_enabled": True,
    "patrol_teleport_dist_px": 200,
    # 瞬移时序：dir_then_key=按住方向键再按瞬移键；key_then_dir=先按瞬移键再给方向
    "patrol_teleport_order": "dir_then_key",
    "patrol_teleport_gap_ms": (24, 56),        # 方向与瞬移键之间的短间隔
    "patrol_teleport_key_hold_ms": (40, 70),   # 瞬移键按住时长
    "patrol_teleport_dir_hold_ms": (70, 110),  # 方向键在瞬移后的续按时长
    "patrol_teleport_settle_ms": (30, 60),     # 收尾后等游戏反应的时间（原 60~90，缩短阻塞）
    # 横向分量至少占总距离的比例：目标主要在正上/正下方时横向瞬移收不到距离，
    # 直接跳过，交给普通走位/补跳，避免“瞬移一下没变化 → 退避 4s”的顿挫。
    "patrol_teleport_min_h_ratio": 0.5,
    # 瞬移后等下一帧新识别结果的最长时间（秒）；超过就放弃本次判定，恢复走位。
    "patrol_teleport_pending_max_s": 0.55,
    "patrol_teleport_cooldown_s": (0.55, 0.9), # 两次瞬移之间的冷却
    "patrol_teleport_min_gain_px": 30.0,       # 瞬移后至少缩短这么多才算有效
    "patrol_teleport_fail_backoff_s": 4.0,     # 瞬移无效后，普通走位的退避时长
    "platform_center": {"x": None, "y": None, "zone_w": 0, "zone_h": 0,
                        "nx": None, "ny": None},
    "platform_deadband_px": 2.0,   # 水平死区（小地图像素）
    # 连续按住：|dx|>进入阈值就按住不放，新识别帧到来看是否松键；
    # 松开阈值 1px，另加 5FPS 的盲走提前量（speed × blind_s）防过冲。
    "platform_hold_enter_px": 3.0,
    "platform_hold_release_px": 1.0,
    "platform_blind_s": 0.2,       # 识别间隔：按下后约 200ms 才能看到下一次位置
    "platform_stale_release_s": 0.8,  # 识别节拍停滞超过它 → 立即松方向键（原 1.2s）
    "platform_stuck_window_s": 1.0,   # 卡住判定时间窗：窗内位移 <1px 才算没进展
    # 卡住默认按“窗内黄菱形真实位移 <1px”判定；旧的“到目标距离缩短量”判据在
    # 过冲振荡时会把正常移动误判为卡住而频繁补跳，置 False 可回到旧行为。
    "platform_stuck_use_displacement": True,
    "platform_stuck_attempts": 2,  # 连续 N 个时间窗没有进展 → 补跳（原 4 秒改 2 秒，反应更快）
    "platform_jump_hold_ms": (64, 96),    # 补跳键按住的随机时长（毫秒）
    "platform_jump_cooldown_s": (0.7, 1.0),  # 水平居中后两次补跳的随机冷却（秒）

    # ---- 回中心点动消振 / 追怪安全边界 ----
    # 追怪安全边界：不许越过容差圈边缘，宁可打不到也不掉下去。
    # 点动消振：实机反馈小步点动反而更容易掉下平台，默认关闭（一律正常连续按住走路），
    # 仅手动把 platform_tap_enabled 置 True 时才启用近中心点动。
    "platform_tap_enabled": False,  # 近中心点动开关：默认关 = 正常连续按住
    "platform_tap_zone_px": 10.0,   # （仅点动开启时生效）|dx|≤max(此值, 2*tol) 改点动
    "platform_tap_max_ms": 80.0,    # （仅点动开启时生效）点动单次按键时长上限（毫秒）
    "patrol_chase_margin_px": 2.0,  # 追怪安全边界 = tol - 此余量，角色贴到边界就停下
    "patrol_vertical_reject_px": 120.0,  # 纵向框间距超过它视为打不到（另一层的怪），不选

    # ---- 目标在上方且黄点 X 卡住：朝目标方向 + 跳跃上平台 ----
    # 怪物明显高于 realme、攻击范围外，同时小地图黄点水平不动（被台阶挡住），
    # 朝目标方向按住并补一次跳跃，尝试跳上平台。
    "upjump_enabled": True,
    "upjump_dy_min_px": 60.0,        # 怪物中心高于 realme 中心多少像素才算“在上方”
    "upjump_stall_s": (1.0, 1.6),    # 黄点 X 连续不动多久触发（每次随机）
    "upjump_cooldown_s": (1.6, 2.8), # 两次上跳的最小间隔（每次随机）
    "upjump_max_tries": 3,           # 同一目标最多尝试次数，超过交给原拉黑/换层逻辑
    "upjump_dir_hold_ms": (80, 160),   # 先按住方向键多久再按跳（毫秒）
    "upjump_dir_keep_ms": (220, 380),  # 跳起后继续按住方向键多久再松（毫秒）

    # ---- 巡逻目标锁定 / 切换迟滞 ----
    # 每帧重新取“最近一只”会在两只怪距离接近时左右摇摆；开启后保持当前目标，
    # 只有新目标明显更近且连续多帧领先才切换；短暂丢帧继续沿最后位置走。
    "patrol_lock_enabled": True,
    "patrol_switch_margin": 0.35,        # 新目标需比当前目标近 35% 以上才换
    "patrol_switch_confirm_frames": 2,   # 新目标需连续领先的识别帧数
    "patrol_lock_hold_s": 0.4,           # 目标短暂丢帧时继续沿最后位置走的时长（秒）
    "patrol_lock_match_min_px": 40.0,    # 判定“同一只怪”的最小中心距离（屏幕像素）
    "patrol_lock_match_ratio": 0.9,      # 同一只怪的中心距离上限 = 该系数 × 框长边

    # ---- 补跳收益评估 / 放弃 ----
    # 每次补跳后等新识别帧比较距离；连续无收益就暂停补跳（平台）或放弃目标（巡逻），
    # 避免“撞墙 → 跳 → 没变化 → 再跳”的死循环。
    "jump_budget_enabled": True,
    "platform_jump_no_gain_limit": 3,    # 连续多少次补跳没缩短距离算无效
    "platform_jump_abandon_s": 8.0,      # 平台模式连续无效后暂停补跳的秒数
    "platform_jump_min_gain_px": 1.0,    # 平台模式一次补跳至少要缩短的小地图像素
    "patrol_jump_min_gain_px": 10.0,     # 平台巡逻一次补跳至少要缩短的屏幕像素
    "platform_center_jump_dy_px": 12.0,  # 平台中心：纵向偏差超过它才补跳（小地图像素）
    "platform_center_jump_max_gap_px": 40.0,  # 中心纵向补跳：框边缘纵向间隙超过它就不跳（0=不限）
    "jump_startup_grace_s": 2.0,         # 脚本启动后这段时间内不补跳（秒，0=关闭）
    "patrol_jump_hold_dir_dy_px": 24.0,  # 巡逻：纵向偏差超过它时保持方向键边走边跳（屏幕像素）
    "patrol_move_jump_cooldown_s": (1.0, 1.8),  # 边走边跳的随机冷却（秒）
    "patrol_jump_skip_s": 8.0,           # 补跳无收益后放弃该目标的秒数（巡逻黑名单）
    # 平台巡逻是否需要跳跃：默认关闭（只靠左右走接近），
    # 设为 True 可恢复原有的边走边跳 / 纵向补跳 / 卡住补跳三种行为。
    # 平台挂机、双层挂机不受此开关影响。
    "patrol_jump_enabled": False,
    "platform_turn_gap_ms": (20, 60),    # 换向：松旧方向键到按新方向键之间的随机间隔（毫秒）
    "platform_press_reaction_ms": (20, 80),  # 首次按下 / 换向前的一次性反应延迟（毫秒）
    "platform_missing_wait": 0.15,  # 看不到角色时松手等待的秒数（须短，主循环还会再 sleep 一次）

    # ---- 长时间离开挂机区域提醒（企业微信）----
    # 平台挂机/平台巡逻：黄菱形离开平台中心容错圈；双层挂机：黄菱形 X 离开安全区。
    # 连续离开超过 away_alert_after_s 秒 → 企业微信提醒一次；回到区域内自动重新计时。
    "away_alert_enabled": True,
    "away_alert_after_s": 300.0,               # 连续离开多久触发（秒，默认 5 分钟，与 key_config 对齐）
    "away_alert_reset_s": 3.0,                 # 连续回到区域内多久才清零计时（防边界抖动反复重置）
    "away_alert_text": "离开挂机区域很久了！",

    # ---- 停手看门狗（只提醒，不做任何恢复动作） ----
    # 连续这么久没有按过攻击键 → 日志 + 企业微信提醒一次，并说明卡在哪。
    "attack_stall_warn_s": 60.0,
    # 识别无输出多久才把「识别无输出 Xs」写进卡点描述（自身不单独提醒）。
    "snap_stall_warn_s": 5.0,

    # ---- 休息点（挂机 → 走到休息点 X → 跳跃 → 休息 → 回到挂机，循环） ----
    # 总开关由界面「启用休息点」控制；关闭时主循环行为与原纯挂机完全一致。
    "rest_enabled": False,
    "rest_point": {"x": None, "y": None, "nx": None, "ny": None,
                   "zone_w": 0, "zone_h": 0},
    "rest_grind_s": 300.0,      # 挂机时长基准（秒），每次进入挂机阶段 ±15% 随机
    "rest_rest_s": 60.0,        # 休息时长基准（秒），每次休息 ±15% 随机
    "rest_arrive_px": 3.0,      # 水平方向停键阈值（小地图像素，控制用）
    "rest_radius_px": 6.0,      # 休息点范围半径（小地图像素）：进入圆内才算到达
    "rest_jump_start_px": 40.0, # 水平距离小于它才从「接近」切到「跳跃靠近」
    "rest_jitter_pct": 0.30,    # 两个时长的随机幅度：0.30 = ±30%

    # ---- 可选的安全边界（原来的子区域，默认关闭） ----
    "use_sub_region_bound": False,  # True 时 me 越出子区域就停手告警
    "sub_margin_px": 1,             # 判定「在子区域内」时四周内缩的像素

    # ---- 启动尺度自检（只提醒不拦截） ----
    # mydata5 的 me/T 只在 ≈100x102 的小地图区域上有效，允许到 size_tolerance 倍；
    # 远超时启动日志给一条醒目提示，不阻止运行，也不改用户画的区域。
    "size_ref_px": (100, 102),
    "size_tolerance": 1.5,

    # ---- 定时按键槽位（预留功能；默认整组关闭） ----
    # 关着的时候主循环行为与之前完全一致：不按键、不打印任何日志。
    # 用法：把某个槽位的 enabled 改成 True；key 填游戏里的按键名（同 kb.down/up，
    # 如 "1"、"f"、"space"）；interval 填"距上次实际触发"的秒数（界面基准值，
    # 不做随机）；hold 是单次按住时长基准秒数，默认 0.02（很短的一次点击），
    # 需要长按就调大（例如 0.5）。
    # 每次按下时，实际按住时长 = max(hold, 下限) × (1 ± timed_hold_jitter_pct)，
    # 每次按下都重新随机，避免机械式固定节奏。
    # 设计意图：与 follow 共用主循环、不开线程，避免和方向键/Z 抢按键状态；
    # 方向键按住期间以及水平推近过程中一律不触发，其余时间（等待目标、已居中按住 Z）
    # 按单调时钟照常触发；被耽搁时只补触发一次，不会把错过的次数一次性补发。
    # 冲突规则：槽位键是方向键 left/right → 启动时忽略并提示；
    # 槽位键是 Z 且 Z 正被 follow 按住 → 本次跳过，Z 松开后只补一次。
    "timed_keys": [
        {"enabled": True, "key": "1", "interval": 420.0, "hold": 0.5},
        {"enabled": False, "key": "2", "interval": 60.0, "hold": 0.02},
        {"enabled": False, "key": "3", "interval": 120.0, "hold": 0.02},
        {"enabled": False, "key": "4", "interval": 300.0, "hold": 0.02},
    ],
    # 按住时长的右偏强度 σ（0.25 约等于多数快、偶尔慢）；设 0 即固定按 hold 执行。
    "timed_hold_jitter_pct": 0.25,
    # 触发间隔的右偏强度：下一次间隔 = interval × lognorm(0, σ)，σ 取区间均值。
    "timed_interval_jitter_pct": (0.15, 0.25),
    # 按住时长下限（秒）：随机结果再小也不会低于该值，默认 60ms。
    "timed_hold_min_s": 0.06,

    # ---- 主循环与提醒 ----
    "poll_interval": 0.04,      # 主循环轮询间隔（秒）：0.08→0.04（~12Hz→~25Hz），
                                 # 与识别区/小地图发布（约 20~27 FPS）同一节拍；
                                 # 0.08 时主循环每 80ms 才读一次小地图，宿主发布再快
                                 # 也只能看到 ~12FPS，是爬绳状态机的最后一道限速。
    # 微信告警总开关：默认 False = 不发微信、不调用 wechat、没有任何同步阻塞，
    # 也不需要填收件人；丢目标时只松 Z 并按 loss_policy 等待。日志不会出现
    # “已发送微信提醒”。改成 True 才启用下面的收件人 / 限频 / loss_wait。
    # 代价：界面通道是同步的，发送期间典型 3~6 秒（最坏 20 秒）脚本不动作，
    # 且会把微信切到前台、发完不切回原窗口（之后的按键会打到微信）。
    "notify_enabled": False,
    "notify_to": "文件传输助手", # 微信收件人（仅 notify_enabled=True 时使用）
    "alert_cooldown": 60.0,     # 两次不同状态告警的最小间隔，防边界抖动刷屏
    "alert_repeat": 600.0,      # 同一状态持续时，隔多久再提醒一次
    "loss_policy": "wait",      # 目标丢失策略："now" 立刻告警；"wait" 等 N 秒
    "loss_wait": 2.0,           # "wait" 策略的等待秒数

    # ---- jc：完全由 UnifiedMonitor (UGP1) 驱动，不再做本地 CV ----
    # 判据只有一个：UM 状态文件里 connected && in_minigame && game_type=="shapes"。
    # 进入 shapes：抑制攻击键 + 每局一次企业微信提醒 + 开始录像；
    # shapes 结束（上述判据由真变假）：等约 3 秒 → 按一次 ESC → 结束录像 → 解除抑制。
    "jc_um_max_age_s": 2.0,       # UM 状态文件超过多久没更新算断线（秒）
    # 小游戏正常 20 秒左右：超时说明 in_minigame 没翻 false（或卡住），
    # 直接按「正常结束」强制收尾（ESC → 恢复挂机），不再无限期抑制。
    "jc_um_shapes_max_s": 30.0,   # shapes 超过这么久没结束 → 强制收尾（秒）
    # shapes 进行中 UM 断线/状态超时：先保持抑制等重连，超过宽限才恢复挂机。
    # 0 = 立即恢复（旧行为）。存在这个宽限是因为“断线”不等于“测谎结束”，
    # 立刻发键会把操作打进小游戏里。
    "jc_um_disconnect_grace_s": 30.0,

    # ---- UM 鼠标跟随：桥接只发布目标，脚本自己走物理输出 ----
    # 每个 tick 只读 um_state.json 里的最新一帧，旧帧直接丢弃、不排队，
    # 快速移动时不会越拖越远。坐标是 UM 的 screen_point（本机桌面绝对坐标），
    # 交给 ms.move_to_screen 按 client_rect + frame_size 换算成串口 M,x,y
    # （与主程序转发同一套换算）；CLICK 帧先移动再点击，落点一致。
    "um_mouse_enabled": True,
    "um_mouse_max_age_s": 0.5,         # 目标超过这么久没更新就丢弃
    "um_mouse_prewarm_enabled": True,  # 每局 shapes 进入先在屏幕中心点一下抢焦点
    "um_mouse_lat_log_s": 5.0,         # 每多少秒输出一行「UM 帧到达→串口发出」时延
    # ---- UM 鼠标拟人化（光标移动 + 点击） ----
    # 与键盘方向键的全链路转身对齐：换向惯性→枢轴→分段移动→落点过冲；
    # 所有时长/位移采样走右偏对数正态。human_enabled=False 时退回瞬时跳转。
    # 实现落在能力层 InputCore.move_to_screen / click，脚本与主程序转发共用。
    "um_mouse_human_enabled": True,
    "um_mouse_step_px": 30.0,                 # 分段移动中位步长（像素）
    "um_mouse_step_sigma": 0.45,              # 段位移的对数正态 sigma
    "um_mouse_gap_ms": (5, 15),               # 段间间隔（毫秒）
    "um_mouse_turn_follow_px": (3, 10),       # 换向惯性：旧方向继续走的像素
    "um_mouse_turn_windup_ms": (20, 60),      # 换向枢轴间隔（毫秒）
    "um_mouse_overshoot_px": (2, 8),          # 落点过冲像素（0/空=关）
    "um_mouse_overshoot_prob": 0.3,           # 过冲触发概率
    "um_mouse_max_steps": 10,                 # 单次移动最多分段数
    "um_mouse_click_reaction_ms": (60, 180),  # 移动到位→按下左键的反应延迟
    "um_mouse_click_hold_ms": (50, 120),      # 左键按住时长

    "jc_alert_enabled": True,     # 总开关（提醒/录像的总闸）
    "jc_alert_sound": False,      # 本地提示音（默认关）
    "jc_alert_webhook": True,     # 有 webhook 配置才发；没有则静默跳过

    # ---- shapes 结束后等约 3 秒再按一次 ESC（不再补左键点击） ----
    "jc_result_esc_enabled": True,
    "jc_result_esc_key": "esc",
    "jc_result_esc_delay_s": (3.5, 6.5),  # 测谎结束后等多久再按 ESC（秒，每次随机）
    "jc_result_esc_hold_ms": (30, 80),  # ESC 每次按住的随机时长（毫秒）

    # ---- jc 触发录像（落在提醒那一处；一局一段，同一时间只允许一路） ----
    # 录的是「外层识别区域」（和分域检测同一块），不是整个屏幕、也不是只录 jc 子区域。
    # 编码按 avc1 → H264 → mp4v → MJPG 依次尝试，Windows 自带解码即可播放。
    "jc_rec_enabled": True,       # 总开关（关掉就完全不碰磁盘）
    "jc_rec_dir": r"E:\w11\自动\测谎截图",   # 保存目录，不存在会自动创建
    "jc_rec_fps": 10,             # 固定帧率：不跟随识别帧（识别帧率低且抖动会像幻灯片）
    # 结束判据：按完结果弹窗的 ESC（或等弹窗超时）才收尾，不再按「jc 离开 N 秒」
    "jc_rec_max_s": 300.0,        # 单段最长录制（秒）：异常时也一定会停
    "jc_rec_max_mb": 2048.0,      # 单段文件上限（MB）：超过就收尾（磁盘占用保护）
    "jc_rec_min_free_mb": 512.0,  # 开始前要留的磁盘余量；录制中低于它就收尾

}


_KEY_CONFIG_PATH = _apply_external_key_config()

# 便于阅读的常量（运行期不修改）
MONSTER_PREFIX = str(CONFIG["monster_prefix"]).strip().rstrip("*").lower() or "monster"
MONSTER = f"{MONSTER_PREFIX}*"
JZ_PREFIX = str(CONFIG["jz_prefix"]).strip().rstrip("*").lower() or "jz"
JZ = f"{JZ_PREFIX}*"
REALME = str(CONFIG["realme_name"]).lower()
MIN_CONF = CONFIG["min_conf"]
MAX_AGE_MS = CONFIG["max_age_ms"]

NOTIFY_TO = CONFIG["notify_to"]
ATTACK_KEY = str(CONFIG["attack_key"]).strip().lower() or "z"
GROUP_ATTACK_KEY = str(CONFIG["group_attack_key"]).strip().lower() or "x"
GROUP_ATTACK_ENABLED = bool(CONFIG.get("group_attack_enabled", False))
GROUP_ATTACK_RANGE = int(CONFIG.get("group_attack_range", 250) or 250)
GROUP_ATTACK_DIRECTION = str(
    CONFIG.get("group_attack_direction", "both") or "both").strip().lower()
if GROUP_ATTACK_DIRECTION not in ("forward", "both"):
    GROUP_ATTACK_DIRECTION = "both"
ATTACK_RANGE = CONFIG["attack_range_px"]
_last_region_error = None


_SNAP_ERR_AT = 0.0


# 模型文件名 → 适用区域尺度（me/T 框尺寸的标定基准）
SIZE_REF_BY_MODEL = {"mydata5": (100, 102), "mydata4": (1024, 574)}


# ---- 企业微信文案（日志另外保留详细判据） ---- #
JC_ALERT_TEXT = "被测谎了！"    # jc 触发提醒时的文案
STOP_TEXT = "脚本停止了"        # 脚本自行结束时的文案
_script_stop_notified = False   # 只发一次：第一个触发的停机路径生效


# ---- jc 触发录像（外层识别区域，一局一段；失败只记日志） ---- #
_JC_REC = None                   # 当前录制对象（同一时间只允许一路）
_JC_REC_LOCK = threading.Lock()


try:
    atexit.register(_jc_rec_stop_all)
except Exception:
    pass


# -------------------- jc：完全由 UnifiedMonitor 驱动 -------------------- #
# 唯一判据：UM 状态文件里 connected && in_minigame && game_type == "shapes"。
# 进入 shapes → 抑制攻击键/方向键 + 每局一次提醒 + 开始录像；
# 判据由真变假 → 按一次 ESC → 结束录像 → 解除抑制。
# phase（PREPARE/PLAY/RESULT/IDLE）只写诊断日志，绝不参与判据：
# UM 的 phase 可能领先或滞后于 in_minigame，两套判据同时生效会重复按 ESC
# 或提前解除抑制。
UM_STATE_NAME = "um_state.json"


_UM_LAST_GOOD = None    # 最近一次成功读到的 um_state 内容（读取瞬时失败时沿用）


# ---- realme 空间先验（脚本内部常量，不写入/不修改宿主配置） ----------------
# 相机跟随时角色屏幕位置近似固定，假框通常离这个位置很远。这里用最近可信
# realme 框做锚点，把远处框在进入攻击判定前剔除；锚点连续失效时自动重锚。
_RP_ENABLED = True
_RP_GATE_X = 100.0              # 锚点横向门限（屏幕像素）
_RP_GATE_Y = 110.0              # 锚点纵向门限（屏幕像素）
_RP_GATE_MAX_EXTRA = 70.0       # 黄菱形位移/锚点老化最多再放宽多少
_RP_MM_MOVE_GAIN = 1.5          # 黄菱形每移动 1px，门限放宽 1.5px
_RP_AGE_GAIN = 12.0             # 锚点每老化 1s，门限放宽 12px
_RP_ANCHOR_TTL_S = 12.0         # 锚点最长有效期
_RP_BOOT_FRAMES = 5             # 启动时先收 5 帧高置信样本建锚
_RP_REANCHOR_FRAMES = 10        # 远处候选连续稳定多少帧后重锚
_RP_REANCHOR_FRAMES_MM = 5      # 黄菱形明显移动时更快重锚
_RP_REANCHOR_MATCH_PX = 40.0    # 远处候选的基础跨帧匹配距离
_RP_REANCHOR_SPEED_PX_S = 260.0 # 连续轨迹按角色移动速度额外允许的位移
_RP_REANCHOR_MATCH_MAX_PX = 140.0 # 间歇漏帧时的最大匹配距离，防止无限放宽
_RP_REANCHOR_FAST_FRAMES = 5    # 单候选高置信且形成移动轨迹时的重锚帧数
_RP_REANCHOR_CONF = 0.25        # 重锚候选的最低置信度
_RP_ANCHOR_SMOOTH = 0.25        # 锚点平滑系数
_RP_SIZE_MIN = 18.0
_RP_SIZE_MAX = 240.0
_RP_ASPECT_MIN = 0.35
_RP_ASPECT_MAX = 2.8
_RP_SIZE_RATIO_MAX = 2.8

# 头顶五角星辅助信号：只加分、不扣分（fail-open），用于多个候选分不开时决胜
_RP_STAR_ENABLED = bool(CONFIG.get("realme_star_enabled", True))
_RP_STAR_WEIGHT = 0.50          # 命中星时最多把候选分数抬高 50%
_RP_STAR_MIN_CANDS = 2          # 只有 ≥2 个候选时才做星检测（单候选无需决胜）
_RP_STAR_HIT = 0.68             # 模板相关度低于此值视为“没找到星”
_RP_STAR_TPL_REL = 15.0 / 73.0  # 星宽 / 角色框宽（参考样本实测）
_RP_STAR_KERNEL = np.ones((3, 3), np.uint8) if _IMAGING_OK else None

# 名字牌辅助信号：宿主界面「学习名字模板」后启用；只加分、不扣分（fail-open）
_RP_NAME_ENABLED = True
_RP_NAME_WEIGHT = 0.50          # 命中名字时最多把候选分数抬高 50%
_RP_NAME_HIT = 0.75             # 模板相关度低于此值视为“不是我的名字”
_RP_NAME_TPL = None
_RP_NAME_TPL_LOADED = False

# 帽子局部模板 + HSV 颜色辅助：保守加分，任一特征缺失时自动降级
_RP_HAT_WEIGHT = 0.25
_RP_HAT_SHAPE_HIT = 0.45
_RP_HAT_COLOR_HIT = 0.40
_RP_HAT_TPL = None
_RP_HAT_TPL_LOADED = False


_RP_STAR_TPL = _realme_star_make_tpl()


# ------------------ 拟人化日志（分类：拟人化 / logs/modules/human.log） ------------------ #
# 宿主的 _log_module_of 按行内 [拟人化] 标签归到「拟人化」分类。事件明细仍走
# _diag（log_verbose 开时才打）；这里始终输出：启动配置摘要一次 + 每 30s 统计一行。
_HST = {"t0": None, "cfg_logged": False, "cnt": {}, "ms": {}}


# ------------------ 键盘节奏层（默认关闭；不叠加采样链路，只做调制/选型） ------------------ #
# 1/f 节奏慢漂移：全局节奏因子缓慢起伏（OU 过程），乘在已采样时长上；
# burst-pause：连续多次快速操作后，在自然停顿点插入一次长停顿；
# 两者都只调制 _human_hold_s 与迟疑点，时长采样仍是单次右偏对数正态。
_RHY = {"t0": None, "factor": 1.0, "burst_n": 0, "burst_need": 0,
        "pause_until": 0.0}


_MM_SNAPSHOT_CACHE = {"at": 0.0, "snap": None}
_MM_SNAPSHOT_TTL_S = 0.025      # 同一控制循环内复用 25ms：走位 10ms 循环每圈最多读一次盘


# ---- 小地图帧率需求（脚本 → 宿主，单向） ---- #
# 宿主读取 app/runtime_demand.json 后动态调整小地图 CV 节拍。
# 爬绳/切层需要高帧率（跳跃滞空只有约 0.5s），走位/站桩可以降频省 CPU。
# 宿主源码运行时 app_dir() = outputs/（与 minimap_state.json 同目录），
# 脚本在 outputs/examples，所以需求文件写到上一级 outputs/。
def _resolve_runtime_dir() -> str:
    um_p = globals().get("um_state_path")
    if um_p:
        try:
            return os.path.dirname(os.path.abspath(str(um_p)))
        except Exception:
            pass
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


_MINIMAP_DEMAND_PATH = os.path.join(_resolve_runtime_dir(), "runtime_demand.json")


_ATK_DIAG_INTERVAL_S = 2.0


_REST_LOG_INTERVAL_S = 5.0


_FULLMAP_LOCATOR = None
_FULLMAP_LAST_LOG = 0.0
_FULLMAP_LAST_LOG_KEY = None   # 影子日志变化门控：内容无变化不重复输出
_FULLMAP_STAT_AT = 0.0


_FULLMAP_GRAPH_CACHE: dict = {}
_FULLMAP_FILTERED_GRAPH: dict = {}     # 拉黑过滤后的拓扑缓存（不落盘，按拉黑组合复用）
_FULLMAP_MOTION = None


# ---- 全图巡路 · 单点跳抓专项测试（fullmap_jump_test）---- #
# 目的：在一个平台上反复「找绳 → 走到起跳点 → 跳抓」，把每次成败与实位偏差
# 写进 outputs/fullmap_jump_test.csv，先把这一个动作跑通，再开其他环节。
_FULLMAP_JUMP_TEST = {"ok": 0, "fail": 0, "on_rope_n": 0, "wait_log_at": 0.0}


# ---- 全图巡路 · 跳抓反解参数测试（fullmap_jump_param_test）---- #
# 反解（_solve_takeoff_live / grab_time_for）依赖 JUMP_VY0 / JUMP_G / JUMP_A_PUSH /
# JUMP_V_MAX 这些设计文档常数与按键延迟，从未真机实测。本模块只在当前平台上做
# 四类跳跃并每隔 20ms 采样（小地图 cx/cy 面板坐标），写入
# outputs/fullmap_jump_param.csv（列同 fullmap_air_calib.csv，另加 trial/mode）：
#   vertical  原地跳（只按跳）                    → 拟合 VY0 / G / 顶点 / H_max / 滞空
#   push_dir  站定后「方向+跳」同时按（方向按住到落地）→ 拟合 A_PUSH / V_MAX
#   run_dir   按住方向跑 0.8s 后起跳（方向保持）     → 测跑速是否带入空中
#   air_dir   原地起跳后 0.12s 再按方向（保持）     → 测空中按方向是否改水平速度
# 每类重复 3 次；不找绳、不抓绳（不按上键）。离线拟合见
# outputs/tools/fit_fullmap_jump_param.py。
_FULLMAP_JUMP_PARAM = {"i": 0, "ok": 0, "skip": 0, "log_at": 0.0,
                       "done_logged": False, "run_id": None, "lost_since": None}
_FULLMAP_JUMP_PARAM_MODES = ("vertical", "push_dir", "run_dir", "air_dir")
_FULLMAP_JUMP_PARAM_REPEAT = 3
# 平台可以很小（实测窄平台只有 90~200px）：不固定整段宽度门槛，改为按当前站位 +
# 发射方向需要的漂移余量自适应：
#   - vertical 无横向漂移，任何位置原地跳；
#   - 其余模式先看当前站位两侧空间，够就直接跳，不够才先挪到发射侧边缘；
#   - 漂移余量只需：air_dir≈55px / push_dir≈95px / run_dir≈170px（实测空中~50-90px
#     + 松键后按键队列刹车~30-45px）。
_JUMP_PARAM_EDGE_MARGIN = 15.0        # 起跳/落点离平台边缘的最小余量（px）
_JUMP_PARAM_WALK_OVERSHOOT = 45.0     # 走位停下后按键队列余量（刹车，约 3 面板px≈48px）
_JUMP_PARAM_NEED_PX = {"vertical": 0.0, "push_dir": 95.0,
                       "run_dir": 170.0, "air_dir": 55.0}


_PLATFORM_LOGGED: set[str] = set()


# ====================================================================== #
# 自动吃药：宿主 OCR 识别血条/蓝条 → 低于设定百分比按加血 / 加蓝键
# ====================================================================== #
_VITAL_CACHE = {"key": None, "data": None}


# 双层挂机按键名映射
_DL_HOLD_KEYS = ("up", "down", "left", "right")
