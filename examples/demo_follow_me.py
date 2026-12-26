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

    # ---- 断线重连（仅本脚本运行且总开关启用时接管） ----
    "reconnect_enabled": False,
    "reconnect_login_mode": "auto",
    "reconnect_account": "",
    "reconnect_password_dpapi": "",
    "reconnect_template_dir": "",
    "reconnect_match_threshold": 0.78,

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
    "attack_track_max_age_ms": 300,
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
    "group_attack_range": 250,  # 群攻横向范围（左右各方向像素），仅 group_attack_enabled=True 时生效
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
    "fullmap_roam_prob": 0.25,           # 到台后偶尔顺路在当前平台多走半段路的概率（0=关闭）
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
    "away_alert_after_s": 30.0,                # 连续离开多久触发（秒，默认 1 分钟）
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

def _apply_external_key_config():
    """读取宿主界面写入的 key_config.json，覆盖 CONFIG 里的按键 / 攻击范围。

    宿主把「攻击键、realme 类别、四向攻击范围、4 个定时槽位」写到程序目录
    （打包后是 exe 同目录，源码运行是 outputs/）。这里按
    环境变量 → 脚本同目录 → 脚本上一层 → exe 同目录 → _MEIPASS 的顺序找。
    文件缺失或损坏时保持内置默认值，不报错。
    """
    paths = []
    env = os.environ.get("YSD_KEY_CONFIG")
    if env:
        paths.append(env)
    here = os.path.dirname(os.path.abspath(__file__))
    paths.append(os.path.join(here, "key_config.json"))
    paths.append(os.path.join(os.path.dirname(here), "key_config.json"))
    if getattr(sys, "frozen", False):
        paths.append(os.path.join(os.path.dirname(sys.executable), "key_config.json"))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        paths.append(os.path.join(meipass, "key_config.json"))

    data = None
    used = None
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            used = path
            break
        except (OSError, ValueError):
            continue
    if not isinstance(data, dict):
        return None

    # 全图巡路：阶段3 开关 / 地图 id / VERIFY 参数（key_config 可覆盖）
    reconnect_on = data.get("reconnect_enabled", CONFIG["reconnect_enabled"])
    if isinstance(reconnect_on, str):
        reconnect_on = reconnect_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["reconnect_enabled"] = bool(reconnect_on)
    login_mode = str(data.get("reconnect_login_mode") or "auto").strip().lower()
    if login_mode in ("auto", "official", "classic"):
        CONFIG["reconnect_login_mode"] = login_mode
    CONFIG["reconnect_account"] = str(data.get("reconnect_account") or "")
    token = str(data.get("reconnect_password_dpapi") or "")
    CONFIG["reconnect_password_dpapi"] = token if token.startswith("dpapi1:") else ""
    CONFIG["reconnect_template_dir"] = str(data.get("reconnect_template_dir") or "")
    try:
        CONFIG["reconnect_match_threshold"] = max(
            0.30, min(0.99, float(data.get("reconnect_match_threshold", 0.78))))
    except (TypeError, ValueError):
        pass
    if "fullmap_autopilot" in data:
        CONFIG["fullmap_autopilot"] = bool(data.get("fullmap_autopilot"))
    if "fullmap_map_id" in data:
        CONFIG["fullmap_map_id"] = str(data.get("fullmap_map_id") or "").strip()
    if "fullmap_jump_test" in data:
        CONFIG["fullmap_jump_test"] = bool(data.get("fullmap_jump_test"))
    if "fullmap_jump_param_test" in data:
        CONFIG["fullmap_jump_param_test"] = bool(data.get("fullmap_jump_param_test"))
    for _name in ("fullmap_verify_window", "fullmap_verify_y_tol"):
        if _name in data:
            try:
                CONFIG[_name] = float(data.get(_name))
            except (TypeError, ValueError):
                pass
    # 驻留点拟人化（A+B）：key_config.json 可覆盖，非法值忽略保持默认。
    _dwell_mode = str(data.get("fullmap_dwell_point_mode") or "").strip().lower()
    if _dwell_mode in ("center", "arrival_bias"):
        CONFIG["fullmap_dwell_point_mode"] = _dwell_mode
    for _name in ("fullmap_dwell_bias_forward_px", "fullmap_dwell_lookahead_gap_px"):
        _val = data.get(_name)
        if isinstance(_val, (list, tuple)) and len(_val) >= 2:
            try:
                CONFIG[_name] = (float(_val[0]), float(_val[1]))
            except (TypeError, ValueError):
                pass
    for _name in ("fullmap_dwell_danger_radius_px", "fullmap_dwell_repeat_shift_px"):
        if _name in data:
            try:
                CONFIG[_name] = float(data.get(_name))
            except (TypeError, ValueError):
                pass
    if "fullmap_dwell_stay_prob" in data:
        try:
            CONFIG["fullmap_dwell_stay_prob"] = min(
                1.0, max(0.0, float(data.get("fullmap_dwell_stay_prob"))))
        except (TypeError, ValueError):
            pass
    if "fullmap_roam_prob" in data:
        try:
            CONFIG["fullmap_roam_prob"] = min(
                1.0, max(0.0, float(data.get("fullmap_roam_prob"))))
        except (TypeError, ValueError):
            pass
    # 2026-12-20：战斗接管结束后的观察停顿已按用户要求彻底去掉（CONFIG 恒为 (0,0)）。
    # 不再从 key_config.json 读 fullmap_interrupt_observe_s：主程序未重启时内存旧值
    # (0.25,0.7) 会被重新写回文件，脚本一启动又被覆盖回「观察 0.35~1.2s」。
    # （要恢复观察停顿时改上面 CONFIG 默认值即可。）

    key = str(data.get("attack_key") or "").strip()
    if key:
        CONFIG["attack_key"] = key.lower()
    # 群攻开关：新字段 group_attack_enabled；旧字段 attack_mode=group 自动迁移
    grp_en = data.get("group_attack_enabled", None)
    if grp_en is None:
        old_mode = str(data.get("attack_mode") or "").strip().lower()
        grp_en = old_mode == "group"
    if isinstance(grp_en, str):
        grp_en = grp_en.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["group_attack_enabled"] = bool(grp_en)
    group_key = str(data.get("group_attack_key") or "").strip()
    if group_key:
        CONFIG["group_attack_key"] = group_key.lower()
    try:
        CONFIG["group_attack_range"] = max(
            0, min(3000, int(data.get("group_attack_range",
                                      CONFIG["group_attack_range"]))))
    except (TypeError, ValueError):
        pass
    group_enemy_on = data.get("group_enemy_enabled", CONFIG["group_enemy_enabled"])
    if isinstance(group_enemy_on, str):
        group_enemy_on = group_enemy_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["group_enemy_enabled"] = bool(group_enemy_on)
    # realme 后缀朝向映射（宿主「类别朝向」）：l/m/r → left/right/middle/none。
    # 之前只写进 key_config.json、脚本没读，导致界面把「中间」配在 realme_m 时
    # 脚本仍按 realme_r=中间 解析，爬绳到顶判定依赖的 saw_mid 起不来。
    for suffix in ("l", "m", "r"):
        facing = str(data.get("realme_facing_" + suffix) or "").strip().lower()
        if facing in ("left", "right", "middle", "none"):
            CONFIG["realme_facing_" + suffix] = facing
    for field in ("jump_key", "teleport_key", "loot_key", "heal_key", "mana_key"):
        val = str(data.get(field) or "").strip()
        if val:
            CONFIG[field] = val.lower()
    loot_on = data.get("loot_enabled", CONFIG.get("loot_enabled", False))
    if isinstance(loot_on, str):
        loot_on = loot_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["loot_enabled"] = bool(loot_on)
    # 自动吃药：总开关；不勾选时脚本不按任何药键
    potion_on = data.get("potion_enabled", CONFIG["potion_enabled"])
    if isinstance(potion_on, str):
        potion_on = potion_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["potion_enabled"] = bool(potion_on)
    # 自动吃药：血量/蓝量阈值百分比（0=关闭），非法值保持默认
    for field in ("hp_potion_pct", "mp_potion_pct"):
        try:
            CONFIG[field] = max(0, min(100, int(float(data.get(field, CONFIG[field])))))
        except (TypeError, ValueError):
            pass
    for field, lo, hi in (("potion_cooldown_s", 0.3, 60.0),
                          ("potion_state_max_age_s", 0.5, 30.0)):
        try:
            CONFIG[field] = max(lo, min(hi, float(data.get(field, CONFIG[field]))))
        except (TypeError, ValueError):
            pass
    # 旧版本默认值 space/t（两个都未改过）→ 迁移到新默认 c/g
    if CONFIG["jump_key"] == "space" and CONFIG["teleport_key"] == "t":
        CONFIG["jump_key"] = "c"
        CONFIG["teleport_key"] = "g"
    mode = str(data.get("grind_mode") or "").strip().lower()
    if mode in ("platform", "patrol", "platform_patrol", "dual_layer", "multi_layer"):
        CONFIG["grind_mode"] = mode
    try:
        CONFIG["tolerance_px"] = max(0, min(5000, int(data.get("tolerance_px",
                                                             CONFIG["tolerance_px"]))))
    except (TypeError, ValueError):
        pass
    for field in ("patrol_range_w_px", "patrol_range_h_px"):
        try:
            CONFIG[field] = max(
                0, min(5000, int(data.get(field, CONFIG[field]))))
        except (TypeError, ValueError):
            pass
    try:
        CONFIG["patrol_teleport_dist_px"] = max(
            0, min(5000, int(data.get("patrol_teleport_dist_px",
                                      CONFIG["patrol_teleport_dist_px"]))))
    except (TypeError, ValueError):
        pass
    tp_order = str(data.get("patrol_teleport_order") or "").strip().lower()
    if tp_order in ("dir_then_key", "key_then_dir"):
        CONFIG["patrol_teleport_order"] = tp_order
    tp_enabled = data.get("patrol_teleport_enabled",
                          CONFIG["patrol_teleport_enabled"])
    if isinstance(tp_enabled, str):
        tp_enabled = tp_enabled.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["patrol_teleport_enabled"] = bool(tp_enabled)
    for _name, _lo, _hi in (
            ("patrol_teleport_min_h_ratio", 0.0, 1.0),
            ("patrol_teleport_pending_max_s", 0.05, 5.0)):
        try:
            CONFIG[_name] = max(
                _lo, min(_hi, float(data.get(_name, CONFIG[_name]))))
        except (TypeError, ValueError):
            pass
    center = data.get("platform_center")
    if isinstance(center, dict):
        def _num(name):
            try:
                val = center.get(name)
                return None if val is None else float(val)
            except (TypeError, ValueError):
                return None
        CONFIG["platform_center"] = {
            "x": _num("x"), "y": _num("y"), "nx": _num("nx"), "ny": _num("ny"),
            "zone_w": int(center.get("zone_w") or 0),
            "zone_h": int(center.get("zone_h") or 0),
        }
    # 休息点：开关 / 坐标（仿平台中心写法）/ 两个时长基准
    rest_on = data.get("rest_enabled", CONFIG["rest_enabled"])
    if isinstance(rest_on, str):
        rest_on = rest_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["rest_enabled"] = bool(rest_on)
    rest_pt = data.get("rest_point")
    if isinstance(rest_pt, dict):
        def _rnum(name):
            try:
                val = rest_pt.get(name)
                return None if val is None else float(val)
            except (TypeError, ValueError):
                return None
        try:
            rzw = max(0, int(rest_pt.get("zone_w") or 0))
            rzh = max(0, int(rest_pt.get("zone_h") or 0))
        except (TypeError, ValueError):
            rzw = rzh = 0
        CONFIG["rest_point"] = {
            "x": _rnum("x"), "y": _rnum("y"),
            "nx": _rnum("nx"), "ny": _rnum("ny"),
            "zone_w": rzw, "zone_h": rzh,
        }
    for field in ("rest_grind_s", "rest_rest_s"):
        try:
            CONFIG[field] = max(
                1.0, min(86400.0, float(data.get(field, CONFIG[field]))))
        except (TypeError, ValueError):
            pass
    try:
        CONFIG["rest_arrive_px"] = max(
            0.5, min(200.0, float(data.get("rest_arrive_px",
                                           CONFIG["rest_arrive_px"]))))
    except (TypeError, ValueError):
        pass
    try:
        CONFIG["rest_radius_px"] = max(
            0.5, min(100.0, float(data.get("rest_radius_px",
                                           CONFIG["rest_radius_px"]))))
    except (TypeError, ValueError):
        pass
    try:
        CONFIG["rest_jump_start_px"] = max(
            0.0, min(1000.0, float(data.get("rest_jump_start_px",
                                            CONFIG["rest_jump_start_px"]))))
    except (TypeError, ValueError):
        pass
    try:
        CONFIG["rest_jitter_pct"] = max(
            0.0, min(0.9, float(data.get("rest_jitter_pct",
                                         CONFIG["rest_jitter_pct"]))))
    except (TypeError, ValueError):
        pass
    name = str(data.get("realme_class") or "").strip()
    if name:
        CONFIG["realme_name"] = name
    rid = str(data.get("realme_id") or "").strip()
    if rid:
        CONFIG["realme_id"] = rid[:32]
    hat_on = data.get("realme_hat_enabled", CONFIG["realme_hat_enabled"])
    if isinstance(hat_on, str):
        hat_on = hat_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["realme_hat_enabled"] = bool(hat_on)
    hat_hsv = data.get("realme_hat_hsv")
    if isinstance(hat_hsv, (list, tuple)) and len(hat_hsv) == 3:
        try:
            h, s, v = (int(float(x)) for x in hat_hsv)
            CONFIG["realme_hat_hsv"] = [max(0, min(179, h)),
                                        max(0, min(255, s)),
                                        max(0, min(255, v))]
        except (TypeError, ValueError):
            pass
    star_on = data.get("realme_star_enabled", CONFIG["realme_star_enabled"])
    if isinstance(star_on, str):
        star_on = star_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["realme_star_enabled"] = bool(star_on)
    # monster 前缀：兼容旧字段 monster_name；允许写成 "monster*"
    prefix = str(data.get("monster_prefix") or data.get("monster_name") or "").strip()
    if prefix:
        CONFIG["monster_prefix"] = prefix.rstrip("*").strip() or "monster"
    jz = str(data.get("jz_prefix") or "").strip()
    if jz:
        CONFIG["jz_prefix"] = jz.rstrip("*").strip() or "jz"
    # 拟人化：开关 / 毫秒区间（[lo, hi] 或单个数字）/ 标量时长
    human_on = data.get("human_enabled", CONFIG["human_enabled"])
    if isinstance(human_on, str):
        human_on = human_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["human_enabled"] = bool(human_on)
    # 右偏对数正态时长开关（关闭即退回均匀分布与固定节拍）
    lognorm_on = data.get("human_lognorm_enabled",
                          CONFIG.get("human_lognorm_enabled", True))
    if isinstance(lognorm_on, str):
        lognorm_on = lognorm_on.strip().lower() in ("1", "true", "yes", "on")
    CONFIG["human_lognorm_enabled"] = bool(lognorm_on)

    def _pair_cfg(field, lo, hi):
        raw = data.get(field)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            raw = [raw, raw]
        if not isinstance(raw, (list, tuple)) or len(raw) < 2:
            return
        try:
            a, b = float(raw[0]), float(raw[1])
        except (TypeError, ValueError):
            return
        a = max(lo, min(hi, a))
        b = max(lo, min(hi, b))
        if b < a:
            a, b = b, a
        CONFIG[field] = (a, b)

    for _field in ("human_attack_reaction_ms", "human_attack_stand_ms",
                   "human_attack_switch_ms", "human_turn_follow_ms",
                   "human_turn_windup_ms", "human_atk_turn_windup_ms",
                   "human_tap_hold_ms"):
        _pair_cfg(_field, 0.0, 2000.0)
    for _field, _hi in (("human_turn_overshoot_tap_ms", 200.0),
                        ("realme_facing_ttl_s", 10.0)):
        try:
            CONFIG[_field] = max(
                0.0, min(_hi, float(data.get(_field, CONFIG[_field]))))
        except (TypeError, ValueError):
            pass
    for _suffix in ("l", "m", "r"):
        _field = "realme_facing_" + _suffix
        _facing = str(data.get(_field, CONFIG[_field]) or "none").strip().lower()
        if _facing in ("left", "right", "middle", "none"):
            CONFIG[_field] = _facing
    rng = data.get("attack_range")
    if isinstance(rng, dict):
        # 旧版兼容：有 left/right 但无 forward → 取 max 作为 forward
        if "forward" not in rng and ("left" in rng or "right" in rng):
            try:
                CONFIG["attack_range_px"]["forward"] = max(
                    int(rng.get("left", 0) or 0),
                    int(rng.get("right", 0) or 0))
            except (TypeError, ValueError):
                pass
        for side in ("up", "down", "forward"):
            try:
                CONFIG["attack_range_px"][side] = max(
                    0, min(3000, int(rng.get(side, CONFIG["attack_range_px"][side]))))
            except (TypeError, ValueError):
                pass
    # 寻怪优化：缺字段不影响，类型不对就保持默认
    def _bool_cfg(name):
        val = data.get(name, CONFIG[name])
        if isinstance(val, str):
            val = val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)

    for _name in ("attack_lock_hysteresis", "attack_predict_enabled",
                  "attack_vertical_enabled", "attack_giveup_enabled",
                  "attack_band_enabled", "attack_rear_box_enabled",
                  "attack_skirmish_enabled"):
        CONFIG[_name] = _bool_cfg(_name)
    for _name, _lo, _hi in (
            ("attack_switch_margin", 0.0, 0.9),
            ("attack_predict_lead_s", 0.0, 1.0),
            ("attack_vertical_jump_s", 0.1, 10.0),
            ("attack_giveup_s", 1.0, 120.0),
            ("attack_retreat_s", 0.5, 60.0),
            ("attack_band_block_s", 0.0, 10.0),
            ("attack_retreat_match_px", 0.0, 2000.0),
            ("attack_behind_x", 0.0, 500.0),
            ("attack_skirmish_distance_px", 0.0, 500.0),
            ("attack_facing_lock_s", 0.0, 2.0),
            ("attack_lock_hold_s", 0.0, 1.0),
            ("monster_tracker_assoc_px", 1.0, 500.0)):
        try:
            CONFIG[_name] = max(
                _lo, min(_hi, float(data.get(_name, CONFIG[_name]))))
        except (TypeError, ValueError):
            pass
    for _name, _lo, _hi in (
            ("attack_predict_frames", 1, 10),
            ("attack_dy_max_px", 0, 2000),
            ("attack_keep_margin_px", 0, 500),
            ("attack_facing_deadband_px", 0, 500),
            ("attack_observation_max_age_ms", 50, 2000),
            ("attack_track_max_age_ms", 50, 1000),
            ("attack_observation_max_misses", 0, 100),
            ("monster_tracker_buffer_ms", 0, 400)):
        try:
            CONFIG[_name] = max(
                _lo, min(_hi, int(data.get(_name, CONFIG[_name]))))
        except (TypeError, ValueError):
            pass
    slots = data.get("timed_keys")
    if isinstance(slots, list):
        merged = []
        for index in range(4):
            base = dict(CONFIG["timed_keys"][index])
            raw = slots[index] if index < len(slots) and isinstance(slots[index], dict) else {}
            base["enabled"] = bool(raw.get("enabled", base["enabled"]))
            base["key"] = str(raw.get("key", base["key"]) or base["key"]).strip().lower()
            try:
                base["hold"] = max(0.0, float(raw.get("hold", base["hold"])))
            except (TypeError, ValueError):
                pass
            try:
                base["interval"] = max(0.01, float(raw.get("interval", base["interval"])))
            except (TypeError, ValueError):
                pass
            merged.append(base)
        CONFIG["timed_keys"] = merged
    return used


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
ATTACK_RANGE = CONFIG["attack_range_px"]
_last_region_error = None


def _attack_key_for_state(state):
    """按群攻开关返回本帧应使用的攻击键。

    群攻开启 + 攻击范围内 ≥2 只 monster → 群体攻击键；否则普通攻击键。
    """
    if (GROUP_ATTACK_ENABLED
            and int(state.get("attack_hit_count", 0) or 0) >= 2):
        return GROUP_ATTACK_KEY
    return ATTACK_KEY


def _clamp(value, low, high):
    return max(low, min(high, value))


def _dist(a, b):
    """两点欧氏距离。"""
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5


def _plausible(det):
    """框的形状合理性检查：过小的噪声框、几乎铺满区域的误框都直接丢弃。"""
    if det.conf < MIN_CONF:
        return False
    w, h = det.width, det.height
    if w < CONFIG["min_box_px"] or h < CONFIG["min_box_px"]:
        return False
    size = det.region_size
    if size and size[0] > 0 and size[1] > 0:
        if w * h > CONFIG["max_box_ratio"] * size[0] * size[1]:
            return False
    return True


def _inside_sub(info, x, y):
    """点 (x,y) 是否在子区域内（四周按 sub_margin_px 内缩）。"""
    m = CONFIG["sub_margin_px"]
    return (info.x + m <= x < info.x + info.w - m
            and info.y + m <= y < info.y + info.h - m)


_SNAP_ERR_AT = 0.0


def _snapshot():
    """取最新一帧快照；me 和 T 都必须从这一帧里挑，保证 seq 相同。"""
    global _SNAP_ERR_AT
    try:
        return detect.latest(max_age_ms=MAX_AGE_MS)
    except Exception as exc:
        now = time.monotonic()
        if now - _SNAP_ERR_AT >= 10.0:      # 读取失败限频，避免逐帧刷屏
            _SNAP_ERR_AT = now
            log(f"读取识别结果失败（忽略本帧，10s 内不再重复）：{exc}")
        return None






def _fmt_box(det):
    """日志用的屏幕框格式。"""
    return _fmt_xyxy(det.screen_xyxy)


def _fmt_xyxy(box):
    if not box:
        return "未知"
    x1, y1, x2, y2 = box
    return f"({x1:.0f},{y1:.0f},{x2:.0f},{y2:.0f})"


def _median(values):
    """中位数；空列表返回 None。偶数个取中间两个的平均。"""
    xs = sorted(v for v in values if v is not None)
    if not xs:
        return None
    mid = len(xs) // 2
    if len(xs) % 2:
        return float(xs[mid])
    return (xs[mid - 1] + xs[mid]) / 2.0


def _zone_of(name: str):
    """命名子区域的屏幕绝对 rect (x, y, w, h)；未绘制返回 None。

    优先走 `region` API 动态读取（脚本运行中重画区域也能拿到新值），读不到时退回
    启动时注入的快照 `me_region`。
    """
    api = globals().get("region")
    if api is not None:
        try:
            info = api.zone(name)
            rect = getattr(info, "screen_rect", None)
            if rect:
                return tuple(int(v) for v in rect)
        except Exception:
            pass
    snap = globals().get({"me": "me_region"}.get(name, ""))
    try:
        return tuple(int(v) for v in snap) if snap else None
    except (TypeError, ValueError):
        return None


# 模型文件名 → 适用区域尺度（me/T 框尺寸的标定基准）
SIZE_REF_BY_MODEL = {"mydata5": (100, 102), "mydata4": (1024, 574)}


def _model_tag() -> str:
    """尽力拿模型文件名（宿主没注入就返回空串）。"""
    cands = [
        globals().get("model_path"),
        globals().get("model"),
        getattr(globals().get("api"), "model_path", None),
        getattr(globals().get("region"), "model_path", None),
    ]
    for val in cands:
        if isinstance(val, str) and val:
            return val.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return ""


def _capture_size():
    """当前 me 推理区域的 (宽, 高)：分域检测下 me/T 只在这块上跑。

    没画 me 位置区域时返回 None —— 这时根本不跑 me/T，
    没有尺度可检查。
    """
    me = _zone_of("me")
    try:
        if me and len(me) >= 4:
            return int(me[2]), int(me[3])
    except (TypeError, ValueError):
        pass
    return None


def _check_region_scale() -> None:
    """小地图改为纯 CV 检测后不再依赖模型尺度；保留空实现避免调用点报错。"""
    return


# -------------------- jc 提醒（只读 UM 状态，不碰画面） -------------------- #
def _jc_webhook_candidates() -> list[str]:
    """wechat_webhook.txt 的候选路径（脚本侧兜底，已去重）。

    宿主旧版在打包后只找 exe 同目录 / _internal；配置文件常放在上层 outputs/，
    于是读不到并静默跳过。这里按「exe 同目录 → 上层的 outputs/ → _MEIPASS →
    脚本目录及其上一级」再找一遍，找不到时把尝试过的路径打进日志。
    """
    bases: list[str] = []
    exe = getattr(sys, "executable", "") or ""
    if exe:
        base = os.path.dirname(os.path.abspath(exe))
        bases.append(base)
        cur = base
        for _ in range(3):
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                break
            cur = parent
            if os.path.basename(cur).lower() == "outputs":
                bases.append(cur)
                break
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        bases.append(meipass)
    script_file = str(globals().get("__file__") or "")
    if script_file:
        script_dir = os.path.dirname(os.path.abspath(script_file))
        bases.append(script_dir)
        bases.append(os.path.dirname(script_dir))
    seen: set[str] = set()
    out: list[str] = []
    for base in bases:
        path = os.path.join(base, "wechat_webhook.txt")
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out


def _jc_webhook_info() -> dict:
    """当前 webhook 的解析结果：url / source / path / candidates。

    先问宿主注入的 wechat（新版会返回来源与候选路径），再读环境变量，
    最后脚本自己按候选路径读文件。candidates 用于日志里说清跳过原因。
    """
    api = globals().get("wechat")
    if api is not None:
        info = getattr(api, "webhook_info", None)
        if callable(info):
            try:
                data = info()
                if isinstance(data, dict) and str(data.get("url") or "").strip():
                    return {"url": str(data["url"]).strip(),
                            "source": str(data.get("source") or "api"),
                            "path": str(data.get("path") or ""),
                            "candidates": list(data.get("candidates") or [])}
            except Exception:
                pass
        try:
            url = str(api.webhook_configured() or "").strip()
            if url:
                return {"url": url, "source": "api", "path": "", "candidates": []}
        except Exception:
            pass
    env = os.environ.get("YSD_WECHAT_WEBHOOK", "").strip()
    candidates = _jc_webhook_candidates()
    if env:
        return {"url": env, "source": "env", "path": "", "candidates": candidates}
    # 源码运行时宿主能按 outputs/ 正确解析，不再用脚本兜底覆盖宿主的结论；
    # 只有打包形态（旧宿主只看 exe 同目录 / _internal）或没有宿主注入时才自己找文件。
    if api is not None and not getattr(sys, "frozen", False):
        return {"url": "", "source": "", "path": "", "candidates": candidates}
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        return {"url": line, "source": "file", "path": path,
                                "candidates": candidates}
        except OSError:
            continue
    return {"url": "", "source": "", "path": "", "candidates": candidates}


def _jc_webhook_url() -> str:
    """当前可用的 webhook 地址；没有配置返回空串（调用方负责把原因打出来）。"""
    return str(_jc_webhook_info().get("url") or "").strip()


def _jc_webhook_desc(info: dict) -> str:
    """一句话说明 webhook 状态：命中的路径，或尝试过的全部路径。"""
    if info.get("url"):
        if info.get("source") == "env":
            return "已配置（环境变量 YSD_WECHAT_WEBHOOK）"
        return f"已配置（{info.get('path')}）"
    tried = "、".join(info.get("candidates") or []) or "（无候选路径）"
    return f"未配置（已尝试：{tried}；也可设置环境变量 YSD_WECHAT_WEBHOOK）"


def _jc_beep() -> None:
    """本地提示音；没有任何声音设备 / 模块缺失都不能影响主循环。

    MessageBeep 是异步的（立即返回，不拖慢按键判定）；不可用时才在线程里
    Beep 一声，避免 200ms 的阻塞卡住 Z 的松开。
    """
    try:
        import winsound
    except Exception:
        return
    try:
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        return
    except Exception:
        pass

    def _beep():
        try:
            winsound.Beep(880, 180)
        except Exception:
            pass

    try:
        threading.Thread(target=_beep, daemon=True, name="jc-alert-beep").start()
    except Exception:
        pass


def _jc_post_webhook(text: str, tag: str = "[提醒]") -> bool:
    """向企业微信 webhook POST 一条文本；没有配置时记一次原因并返回 False。

    标准库 urllib、超时 3 秒、失败只记日志不重试（提醒是提示性质，不能拖住主循环）。
    无论成功、失败还是没配置，都写一条日志（含 HTTP 状态 / errcode / 尝试路径）。
    `tag` 只影响日志前缀（jc 提醒用 [提醒]，脚本停止用 [停止]），通道完全相同。
    """
    info = _jc_webhook_info()
    url = str(info.get("url") or "").strip()
    if not url:
        # 每次提醒都必须留下「为什么没发」，不能用诊断开关吞掉
        log(f"{tag} 企业微信未发送：{_jc_webhook_desc(info)}")
        return False
    try:
        import json
        import urllib.request

        body = json.dumps({"msgtype": "text", "text": {"content": text}},
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            status = getattr(resp, "status", None)
            raw = resp.read(512)
        try:
            data = json.loads(raw.decode("utf-8", "replace") or "{}")
        except ValueError:
            data = {}
        if data.get("errcode", 0) not in (0, None):
            log(f"{tag} 企业微信发送失败：HTTP {status} "
                f"errcode={data.get('errcode')} errmsg={data.get('errmsg')}（不重试）")
            return False
        log(f"{tag} 企业微信已发送（HTTP {status}，errcode={data.get('errcode', 0)}，"
            f"errmsg={data.get('errmsg', '')}）")
        return True
    except Exception as exc:
        log(f"{tag} 企业微信发送失败（只记日志，不重试）："
            f"{type(exc).__name__}: {exc}")
        return False


# ---- 企业微信文案（日志另外保留详细判据） ---- #
JC_ALERT_TEXT = "被测谎了！"    # jc 触发提醒时的文案
STOP_TEXT = "脚本停止了"        # 脚本自行结束时的文案
_script_stop_notified = False   # 只发一次：第一个触发的停机路径生效


def _realme_still_watchdog(state, mm, now) -> None:
    """小地图上 realme 长时间没移动 → 抛异常停止脚本。

    只统计“有位置”的帧：小地图丢帧（拿不到黄菱形）直接跳过，不累计时间，
    避免识别丢失被误判成“角色没动”。位置与上一次记录的基准点距离
    ≥ realme_still_move_px 就重新计时。
    """
    pos = _realme_me_pos(mm)
    if pos is None:
        return
    cx, cy = pos
    th = float(CONFIG.get("realme_still_move_px", 1.5))
    ref = state.get("realme_still_pos")
    if (ref is None
            or math.hypot(cx - float(ref[0]), cy - float(ref[1])) >= th):
        state["realme_still_pos"] = (cx, cy)
        state["realme_still_since"] = now
        state["ml_still_recover_n"] = 0
        state.pop("ml_still_deadline", None)
        return
    since = state.get("realme_still_since")
    if since is None:
        state["realme_still_since"] = now
        return
    limit = float(CONFIG.get("realme_still_stop_s", 60.0))
    mode = str(state.get("active_mode") or CONFIG.get("grind_mode") or "")
    if mode != "multi_layer":
        state.pop("ml_still_deadline", None)
    recover_s = float(CONFIG.get("multi_layer_still_recover_s", 45.0))
    recover_max = max(0, int(CONFIG.get("multi_layer_still_recover_max", 2)))
    recover_n = int(state.get("ml_still_recover_n") or 0)
    if (mode == "multi_layer" and recover_s > 0.0
            and now - float(since) >= recover_s and recover_n < recover_max):
        # 先恢复再停止：无入口、层表误判、状态残留都可能让角色静止，
        # 直接杀脚本会把本可恢复的等待变成停机。重置状态机、清黑名单并反向，
        # 给一次重新规划的机会；实际移动后 recover_n 会清零。
        # 最终停止期限只记录一次，不能被每次恢复不断向后推。
        if limit > 0 and state.get("ml_still_deadline") is None:
            state["ml_still_deadline"] = float(since) + limit
        old_dir = str(state.get("ml_dir") or "down")
        _reset_dual_layer_runtime(state, "多层挂机静止看门狗：自动恢复")
        state["ml_still_recover_n"] = recover_n + 1
        state["ml_dir"] = "up" if old_dir == "down" else "down"
        state["realme_still_pos"] = (cx, cy)
        state["realme_still_since"] = now
        log(f"[看门狗] realme 已 {now - float(since):.0f}s 没有移动"
            f"（小地图 {cx:.1f},{cy:.1f}），第 {recover_n + 1}/{recover_max} 次"
            f"自动恢复：清空换层状态与黑名单，方向改为 {state['ml_dir']}")
        return
    deadline = (state.get("ml_still_deadline") if mode == "multi_layer" else None)
    stop_at = float(deadline) if deadline is not None else float(since) + limit
    if limit > 0 and now >= stop_at:
        total_s = now - (float(deadline) - limit) if deadline is not None else now - float(since)
        log(f"[看门狗] realme 已累计 {total_s:.0f}s 没有移动"
            f"（小地图 {cx:.1f},{cy:.1f}），自动恢复后仍无效，停止脚本")
        raise RuntimeError("realme 长时间没有移动")


def _notify_script_stopped(reason: str) -> None:
    """脚本自行结束的唯一出口：同一个 webhook 发一条「脚本停止了」。

    覆盖脚本自己能执行到最后的停机路径：垂直判定停机、缺屏幕坐标、
    未捕获异常终止。只发一次（后面的路径直接返回），发送失败只记日志。

    做不到的情况：宿主「停止」按钮 / F12 急停是进程级强杀（TerminateProcess），
    本函数不会被执行——强杀不给 Python 任何收尾机会，`finally` 也不会跑；
    那种情况只能由宿主在 terminate 前先发通知（当前宿主没有这个时序）。
    """
    global _script_stop_notified
    if _script_stop_notified:
        return
    _script_stop_notified = True
    log(f"脚本停止（{reason}）→ 企业微信发送「{STOP_TEXT}」")
    try:
        _jc_rec_stop_all(f"脚本停止（{reason}）")   # 先把录像收尾（写完索引）再发通知
    except Exception:
        pass
    _jc_post_webhook(STOP_TEXT, tag="[停止]")


# ---- jc 触发录像（外层识别区域，一局一段；失败只记日志） ---- #
_JC_REC = None                   # 当前录制对象（同一时间只允许一路）
_JC_REC_LOCK = threading.Lock()


def _jc_rec_rect():
    """录像区域 = 当前识别区域（camera/lkvm 为 camera_rect，屏幕/窗口为外层区域）。

    尺寸/位置完全取自宿主识别用的 ROI；不再把坐标夹到主屏，避免把
    LKVM/采集卡的帧内坐标误当成屏幕坐标。不可用返回 None。
    """
    api = globals().get("screen")
    fn = getattr(api, "recognized_rect", None)
    if fn is None:
        return None
    try:
        raw = fn()
        x, y, w, h = (int(v) for v in raw)
    except Exception:
        return None
    if w <= 0 or h <= 0:
        return None
    return (x, y, w, h)


class _JcRecorder(threading.Thread):
    """shapes 进入后录识别区域，直到按完 ESC / UM 断线 / 兜底超时 / 到达上限。

    - 帧率固定 `jc_rec_fps`，不跟随识别帧（识别帧率低且有抖动，复用会像幻灯片）；
    - 编码按 avc1(mp4) → H264(mp4) → mp4v(mp4) → MJPG(avi) 依次尝试，
      哪个 `isOpened()` 成功就用哪个；Windows 10/11 自带 H.264 / MPEG-4 Part 2 /
      MJPEG 解码，不装额外解码器也能直接播放；
    - 取帧统一交给宿主的 screen.grab_recognized()：camera/LKVM 按 camera_rect
      从源帧裁剪，屏幕/窗口走原 grab；尺寸严格等于识别区域；
    - 任何异常都只记日志、本线程自行退出，主流程完全不受影响。
    """

    def __init__(self, folder, rect, base, grabber, fps, max_s, max_mb,
                 min_free_mb, on_done):
        super().__init__(daemon=True, name="jc-recorder")
        self.grabber = grabber
        self.folder = folder
        w = max(16, int(rect[2]) - int(rect[2]) % 2)   # 多数编码器要求偶数宽高
        h = max(16, int(rect[3]) - int(rect[3]) % 2)
        self.rect = (int(rect[0]), int(rect[1]), w, h)
        self.base = base
        self.fps = max(1.0, float(fps))
        self.max_s = max(1.0, float(max_s))
        self.max_mb = max(1.0, float(max_mb))
        self.max_bytes = self.max_mb * 1048576.0
        self.min_free_bytes = max(0.0, float(min_free_mb)) * 1048576.0
        self.on_done = on_done
        self.stop_event = threading.Event()
        self.reason = ""
        self.path = ""
        self.frames = 0
        self.started_at = 0.0

    def request_stop(self, reason: str) -> None:
        if not self.reason:
            self.reason = str(reason)
        self.stop_event.set()

    def _open_writer(self):
        """按兼容性从高到低试编码器；返回 (writer, path, 最后一次错误)。

        顺序按「Windows 自带、无需额外 dll」优先：mp4v → MJPG → avc1 → H264。
        avc1/H264 依赖 FFmpeg 的 libopenh264，缺 dll 时会先打印
        "Failed to load OpenH264 library"，所以放到最后，正常机器根本不会走到。
        """
        last_err = ""
        for fourcc, ext in (("mp4v", ".mp4"), ("MJPG", ".avi"),
                            ("avc1", ".mp4"), ("H264", ".mp4")):
            path = os.path.join(self.folder, self.base + ext)
            writer = None
            try:
                writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*fourcc),
                                         self.fps, (self.rect[2], self.rect[3]))
            except Exception as exc:
                last_err = f"{fourcc}: {type(exc).__name__}: {exc}"
            if writer is not None and writer.isOpened():
                _diag(f"[录像] 编码器={fourcc} 文件={os.path.basename(path)}")
                return writer, path, ""      # 成功：绝不能 release，交给录制线程
            if writer is not None:
                last_err = last_err or f"{fourcc} 打开失败"
                try:
                    writer.release()
                except Exception:
                    pass
            try:
                if os.path.exists(path) and os.path.getsize(path) == 0:
                    os.remove(path)          # 失败的编码器不留 0 字节空文件
            except OSError:
                pass
        return None, "", last_err

    def run(self) -> None:
        writer = None
        try:
            self.started_at = time.monotonic()
            writer, self.path, _err = self._open_writer()
            if writer is None:
                log("[录像] 没有可用编码器（mp4v/MJPG/avc1/H264 都打不开）→ 本次不录像"
                    + (f"：{_err}" if _err else ""))
                return
            w, h = self.rect[2], self.rect[3]
            period = 1.0 / self.fps
            next_t = time.monotonic()
            last_chk = next_t
            fails = 0
            while not self.stop_event.is_set():
                now = time.monotonic()
                if now - self.started_at >= self.max_s:
                    self.request_stop(f"到达最长录制 {self.max_s:g}s")
                    break
                try:
                    frame = self.grabber()
                    if frame is None:
                        raise RuntimeError("识别区域抓取返回空帧")
                    if frame.shape[0] < h or frame.shape[1] < w:
                        raise RuntimeError(
                            f"识别区域取帧过小：{frame.shape[1]}×{frame.shape[0]}"
                            f" < {w}×{h}")
                    if frame.shape[0] != h or frame.shape[1] != w:
                        # 编码器要求偶数宽高；识别区域是奇数时只裁掉最右/最下 1px
                        frame = np.ascontiguousarray(frame[:h, :w])
                    writer.write(frame)
                    self.frames += 1
                    fails = 0
                except Exception as exc:   # 抓取/编码偶发失败：连续 20 次才放弃
                    fails += 1
                    if fails >= 20:
                        self.request_stop(
                            f"连续抓取识别区域失败 {fails} 次"
                            f"（{type(exc).__name__}: {exc}）")
                        break
                if now - last_chk >= 1.0:   # 每秒一次磁盘占用检查
                    last_chk = now
                    try:
                        size = os.path.getsize(self.path)
                    except OSError:
                        size = 0
                    if size >= self.max_bytes:
                        self.request_stop(f"文件达到上限 {self.max_mb:g}MB")
                        break
                    try:
                        free = shutil.disk_usage(self.folder).free
                    except OSError:
                        free = self.min_free_bytes
                    if free < self.min_free_bytes:
                        self.request_stop(f"磁盘剩余不足 {self.min_free_bytes / 1048576.0:g}MB")
                        break
                next_t += period
                delay = next_t - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_t = time.monotonic()      # 跟不上就丢帧，不补录
        except Exception as exc:
            self.reason = self.reason or f"异常 {type(exc).__name__}: {exc}"
            log(f"[录像] 录制异常终止（不影响主流程）：{type(exc).__name__}: {exc}")
        finally:
            try:
                if writer is not None:
                    writer.release()           # 收尾写索引，mp4/avi 才能正常播放
            except Exception:
                pass
            secs = (time.monotonic() - self.started_at) if self.started_at else 0.0
            if self.path:
                try:
                    mb = os.path.getsize(self.path) / 1048576.0
                except OSError:
                    mb = 0.0
                if self.frames == 0:
                    log("[录像] 写入 0 帧，文件可能无效（编码器未真正生效）："
                        f"{self.path}")
                _diag(f"[录像] 结束（{self.reason or '正常'}）：{self.path}，"
                    f"{secs:.1f}s，{self.frames} 帧，{mb:.1f} MB")
            try:
                if callable(self.on_done):
                    self.on_done(self)
            except Exception:
                pass


def _jc_rec_done(rec) -> None:
    """录制线程收尾后清掉全局引用，允许下一局再开新文件。"""
    global _JC_REC
    with _JC_REC_LOCK:
        if _JC_REC is rec:
            _JC_REC = None


def _jc_rec_start(state, key=None) -> None:
    """进入 shapes 时开录（失败只记日志，绝不影响提醒与主流程）。

    - 区域 = 外层识别区域；没框选 / 区域无效 → 不录，只记一条原因；
    - 同一时间只允许一路：已有录制在进行时只记日志，不开第二个文件；
    - 开录前检查磁盘余量；文件名带毫秒时间戳 + 本局 game_number/round_id。
    """
    global _JC_REC
    if not CONFIG.get("jc_rec_enabled", True):
        return
    try:
        folder = str(CONFIG.get("jc_rec_dir") or "").strip()
        if not folder:
            return
        with _JC_REC_LOCK:
            cur = _JC_REC
            if cur is not None and cur.is_alive():
                _diag("[录像] 已有一路录制在进行 → 本次触发不再开第二个文件")
                return
        if not _IMAGING_OK:
            log("[录像] 缺少 cv2/numpy，跳过录制")
            return
        screen_api = globals().get("screen")
        grabber = getattr(screen_api, "grab_recognized", None)
        if grabber is None:
            log("[录像] 宿主未提供识别区域抓取接口 → 本次不录像")
            return
        rect = _jc_rec_rect()
        if rect is None:
            log("[录像] 没有可用的识别区域（camera_rect/ROI 未配置或无效）→ 本次不录像")
            return
        os.makedirs(folder, exist_ok=True)
        min_free = float(CONFIG.get("jc_rec_min_free_mb", 512.0))
        free_mb = shutil.disk_usage(folder).free / 1048576.0
        if free_mb < min_free:
            log(f"[录像] 磁盘剩余 {free_mb:.0f}MB < {min_free:.0f}MB → 本次不录像")
            return
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        ms = int(time.time() * 1000) % 1000
        if key:
            base = f"jc_{stamp}_{ms:03d}_shapes_{key[0]}-{key[1]}"
        else:
            base = f"jc_{stamp}_{ms:03d}_shapes"
        rec = _JcRecorder(
            folder, rect, base, grabber,
            fps=CONFIG.get("jc_rec_fps", 10),
            max_s=CONFIG.get("jc_rec_max_s", 300.0),
            max_mb=CONFIG.get("jc_rec_max_mb", 2048.0),
            min_free_mb=min_free,
            on_done=_jc_rec_done)
        with _JC_REC_LOCK:
            _JC_REC = rec
        state["jc_rec_started_at"] = time.monotonic()
        state["jc_rec_stopped"] = False
        rec.start()
        log(f"[录像] shapes 进入 → 开始录识别区域 {rect[2]}×{rect[3]} @ "
            f"{float(CONFIG.get('jc_rec_fps', 10)):g}fps："
            f"{os.path.join(folder, base)}.mp4|.avi")
    except Exception as exc:
        log(f"[录像] 启动失败（不影响主流程）：{type(exc).__name__}: {exc}")


def _jc_rec_stop(reason: str) -> None:
    """请求结束当前那一路录制，并只记一条可见日志（重复调用安全）。"""
    rec = _JC_REC
    if rec is None or not rec.is_alive():
        return
    rec.request_stop(reason)
    log(f"[录像] {reason} → 结束本段录像")


def _jc_rec_busy() -> bool:
    """当前是否还有一路录制在跑（不会创建、不会启动）。"""
    rec = _JC_REC
    return bool(rec is not None and rec.is_alive())


def _jc_rec_stop_all(reason: str = "脚本结束") -> None:
    """脚本退出前停录并等文件写完索引（atexit 调用）。"""
    rec = _JC_REC
    if rec is None:
        return
    rec.request_stop(reason)
    try:
        rec.join(2.0)
    except Exception:
        pass


try:
    atexit.register(_jc_rec_stop_all)
except Exception:
    pass


def _diag(text: str) -> None:
    """诊断日志：默认静默（CONFIG["log_verbose"]=False），排障时才输出。"""
    if CONFIG.get("log_verbose"):
        log(text)


# -------------------- jc：完全由 UnifiedMonitor 驱动 -------------------- #
# 唯一判据：UM 状态文件里 connected && in_minigame && game_type == "shapes"。
# 进入 shapes → 抑制攻击键/方向键 + 每局一次提醒 + 开始录像；
# 判据由真变假 → 按一次 ESC → 结束录像 → 解除抑制。
# phase（PREPARE/PLAY/RESULT/IDLE）只写诊断日志，绝不参与判据：
# UM 的 phase 可能领先或滞后于 in_minigame，两套判据同时生效会重复按 ESC
# 或提前解除抑制。
UM_STATE_NAME = "um_state.json"


def _um_state_path() -> str:
    """UM 状态文件路径：优先宿主注入的 um_state_path，兜底脚本上一级（outputs/）。"""
    injected = globals().get("um_state_path")
    if injected:
        return str(injected)
    script_file = str(globals().get("__file__") or "")
    if script_file:
        return os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(script_file))), UM_STATE_NAME)
    return ""


_UM_LAST_GOOD = None    # 最近一次成功读到的 um_state 内容（读取瞬时失败时沿用）


def _um_state():
    """读 UnifiedMonitor 状态文件；返回 dict（含 _age/_online），不可读返回 None。

    断线判定：文件不存在 / 读取失败 / connected=False / ts 超过
    jc_um_max_age_s 未更新（长时间收不到帧）。ts 是宿主进程写的
    time.monotonic()，Windows 上 monotonic 以系统启动为基准、跨进程一致。

    读取瞬时失败（宿主原子替换写入时文件被占用 / 半截 JSON）时沿用上一次
    成功的内容，由 ts 超时决定是否真的掉线，避免单次读失败误判断线。
    """
    path = _um_state_path()
    if not path:
        return None
    global _UM_LAST_GOOD
    data = None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        data = _UM_LAST_GOOD
    if not isinstance(data, dict):
        return None
    _UM_LAST_GOOD = data
    data = dict(data)
    try:
        ts = float(data.get("ts") or 0.0)
    except (TypeError, ValueError):
        ts = 0.0
    age = (time.monotonic() - ts) if ts else 1e9
    max_age = max(0.0, float(CONFIG.get("jc_um_max_age_s", 2.0)))
    data["_age"] = age
    data["_online"] = bool(data.get("connected")) and ts > 0 and age <= max_age
    return data


def _um_round_key(um):
    """(game_number, round_id) 作为「一局」的去重键；两者都是 0 时返回 None。"""
    if not um:
        return None
    try:
        game = int(um.get("game_number") or 0)
        rnd = int(um.get("round_id") or 0)
    except (TypeError, ValueError):
        return None
    return (game, rnd) if (game or rnd) else None


def _um_is_shapes(um) -> bool:
    """唯一判据：UM 在线，且 in_minigame=True、game_type == shapes。"""
    if not um or not um.get("_online"):
        return False
    if not um.get("in_minigame"):
        return False
    return str(um.get("game_type") or "").strip().lower() == "shapes"


def _um_mouse_latency(state, latency_ms: float) -> None:
    """累计「UM 帧到达 → 串口发出」时延，按周期打一行 n/均值/最大值。"""
    state["um_mouse_lat_n"] = int(state.get("um_mouse_lat_n") or 0) + 1
    state["um_mouse_lat_sum"] = float(state.get("um_mouse_lat_sum") or 0.0) + latency_ms
    state["um_mouse_lat_max"] = max(
        float(state.get("um_mouse_lat_max") or 0.0), latency_ms)
    period = max(0.5, float(CONFIG.get("um_mouse_lat_log_s", 5.0)))
    now = time.monotonic()
    if now - float(state.get("um_mouse_lat_log_at") or 0.0) < period:
        return
    n = int(state.get("um_mouse_lat_n") or 0)
    if n <= 0:
        state["um_mouse_lat_log_at"] = now
        return
    avg = float(state.get("um_mouse_lat_sum") or 0.0) / n
    log(f"[UM 鼠标] 时延（UM 帧到达→串口发出）{period:g}s：n={n} "
        f"均值={avg:.1f}ms 最大={float(state.get('um_mouse_lat_max') or 0.0):.1f}ms"
        "（只消费最新帧，不排队）")
    state["um_mouse_lat_n"] = 0
    state["um_mouse_lat_sum"] = 0.0
    state["um_mouse_lat_max"] = 0.0
    state["um_mouse_lat_log_at"] = now


def _um_mouse_human_on() -> tuple[bool, bool]:
    """UM 鼠标拟人化开关：(human, lognorm)，与总开关/对数正态开关联动。"""
    human = bool(CONFIG.get("um_mouse_human_enabled", True)
                 and CONFIG.get("human_enabled", True))
    return human, bool(human and CONFIG.get("human_lognorm_enabled", True))


def _um_move_kwargs_direct() -> dict:
    """直达（指令级）移动的拟人化参数：校准等一次性跳变路径用。

    这类路径没有指针平滑层推进，拟人化由 InputCore 全权负责
    （换向惯性/枢轴 + 右偏分段 + 落点过冲）。
    """
    human, lognorm = _um_mouse_human_on()
    if not human:
        return {"human": False, "lognorm": False}
    return {
        "human": True, "lognorm": lognorm,
        "step_px": float(CONFIG.get("um_mouse_step_px", 30.0)),
        "step_sigma": float(CONFIG.get("um_mouse_step_sigma", 0.45)),
        "gap_ms": CONFIG.get("um_mouse_gap_ms", (5, 15)),
        "turn_follow_px": CONFIG.get("um_mouse_turn_follow_px", (3, 10)),
        "turn_windup_ms": CONFIG.get("um_mouse_turn_windup_ms", (20, 60)),
        "overshoot_px": CONFIG.get("um_mouse_overshoot_px", (2, 8)),
        "overshoot_prob": float(CONFIG.get("um_mouse_overshoot_prob", 0.3)),
        "max_steps": int(CONFIG.get("um_mouse_max_steps", 10)),
    }


def _um_move_kwargs() -> dict:
    """指针平滑层内层参数：平滑开启时内层直通，避免双层拟人化叠加。

    轨迹拟人化（连续微步+弧线+比例减速+微抖+换向枢轴/微停顿/自然过冲）
    由平滑层全权负责；平滑关闭时才退回 InputCore 指令级拟人化兜底。
    human 总开关关闭时两种情况都直接走瞬时跳转。
    """
    if (CONFIG.get("human_enabled", True)
            and CONFIG.get("pointer_smooth_enabled", True)):
        return {"human": False, "lognorm": False}
    return _um_move_kwargs_direct()


def _um_click_kwargs() -> dict:
    """组装 ms.click 的拟人化参数（反应延迟 + 按住时长）。"""
    human, lognorm = _um_mouse_human_on()
    if not human:
        return {"human": False, "lognorm": False}
    return {
        "human": True, "lognorm": lognorm,
        "reaction_ms": CONFIG.get("um_mouse_click_reaction_ms", (60, 180)),
        "hold_ms": CONFIG.get("um_mouse_click_hold_ms", (50, 120)),
    }


def _ptr_trail_path() -> str:
    """鼠标轨迹文件：与 um_state.json 同目录（outputs/）。"""
    um_path = _um_state_path()
    if um_path:
        folder = os.path.dirname(os.path.abspath(um_path))
    else:
        script_file = str(globals().get("__file__") or "")
        if not script_file:
            return ""
        folder = os.path.dirname(os.path.dirname(os.path.abspath(script_file)))
    return os.path.join(folder, "pointer_trail.json")


def _ptr_trail_flush(state, force: bool = False) -> None:
    """把指针轨迹写盘（节流）；主程序预览按这个文件画青色折线。"""
    now = time.monotonic()
    period = max(0.02, float(CONFIG.get("pointer_trail_flush_ms", 60)) / 1000.0)
    if not force and now - float(state.get("ptr_trail_flush_at") or 0.0) < period:
        return
    state["ptr_trail_flush_at"] = now
    trail = state.get("ptr_trail")
    if not isinstance(trail, list) or not trail:
        return
    path = _ptr_trail_path()
    if not path:
        return
    if not state.get("ptr_trail_session"):
        state["ptr_trail_session"] = time.time()
    payload = {"session": float(state.get("ptr_trail_session") or 0.0),
               "ts": time.time(), "points": trail}
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, path)
    except Exception:
        pass


def _ptr_trail_add(state, x: float, y: float) -> None:
    """记录一个实际指针点（屏幕坐标），用于预览轨迹线。"""
    if not CONFIG.get("pointer_trail_enabled", True):
        return
    try:
        fx, fy = float(x), float(y)
    except (TypeError, ValueError):
        return
    trail = state.get("ptr_trail")
    if not isinstance(trail, list):
        trail = []
        state["ptr_trail"] = trail
    if trail:
        try:
            lx, ly = trail[-1]
            if abs(fx - float(lx)) < 1.0 and abs(fy - float(ly)) < 1.0:
                return
        except (TypeError, ValueError):
            pass
    trail.append((round(fx, 1), round(fy, 1)))
    limit = max(20, int(CONFIG.get("pointer_trail_max_points", 400)))
    if len(trail) > limit:
        del trail[:len(trail) - limit]
    _ptr_trail_flush(state)


def _ptr_state_path() -> str:
    """指针落点记忆文件：与 um_state.json 同目录（outputs/）。"""
    um_path = _um_state_path()
    if um_path:
        folder = os.path.dirname(os.path.abspath(um_path))
    else:
        script_file = str(globals().get("__file__") or "")
        if not script_file:
            return ""
        folder = os.path.dirname(os.path.dirname(os.path.abspath(script_file)))
    return os.path.join(folder, "mouse_cursor_state.json")


def _ptr_load_seed(info):
    """读上次远端落点（优先键鼠转发写入的归一化 u,v）；不可用返回 None。

    manual_forward 落盘的是归一化比例（u,v），跨窗口尺寸/分辨率都能用；
    脚本自己落盘的是屏幕像素（x,y）。两者都按当前 client_rect 换回屏幕点。
    """
    if not CONFIG.get("pointer_cursor_state_persist", True):
        return None
    path = _ptr_state_path()
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        ts = float(data.get("ts") or 0.0)
    except (TypeError, ValueError):
        ts = 0.0
    ttl = float(CONFIG.get("pointer_cursor_state_ttl_s", 1800.0))
    if ts and ttl > 0 and (time.time() - ts) > ttl:
        return None
    rect = _ptr_client_rect(info)
    try:
        if "u" in data and "v" in data and rect is not None:
            left, top, width, height = rect
            u = min(max(float(data["u"]), 0.0), 1.0)
            v = min(max(float(data["v"]), 0.0), 1.0)
            return (left + u * (width - 1), top + v * (height - 1))
        return (float(data["x"]), float(data["y"]))
    except (TypeError, ValueError, KeyError):
        return None


def _ptr_save(state, info=None) -> None:
    """记录当前指针模型落点，供下次启动续接（跨进程连续）。

    有 client_rect 时同时写归一化 u,v（推荐，跨窗口尺寸可复用）。
    """
    if not CONFIG.get("pointer_cursor_state_persist", True):
        return
    try:
        x = float(state.get("ptr_x"))
        y = float(state.get("ptr_y"))
    except (TypeError, ValueError):
        return
    path = _ptr_state_path()
    if not path:
        return
    payload = {"x": round(x, 2), "y": round(y, 2), "ts": time.time()}
    rect = _ptr_client_rect(info)
    if rect is not None:
        left, top, width, height = rect
        if width > 1 and height > 1:
            payload["u"] = round(min(max((x - left) / (width - 1), 0.0), 1.0), 6)
            payload["v"] = round(min(max((y - top) / (height - 1), 0.0), 1.0), 6)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, path)
    except Exception:
        pass


def _ptr_client_rect(info):
    """取 UM 客户区 (left, top, width, height)；无效返回 None。"""
    rect = info.get("client_rect") if isinstance(info, dict) else None
    if not (isinstance(rect, (list, tuple)) and len(rect) >= 4):
        return None
    try:
        left, top = float(rect[0]), float(rect[1])
        width, height = float(rect[2]), float(rect[3])
    except (TypeError, ValueError, IndexError):
        return None
    if width <= 1 or height <= 1:
        return None
    return left, top, width, height


def _ptr_ensure(state, tx: float, ty: float, info) -> bool:
    """确保存在指针模型位置；首次建立时做「续接/滑入」，绝不整屏瞬移。"""
    if state.get("ptr_x") is not None and state.get("ptr_y") is not None:
        return True
    rect = _ptr_client_rect(info)
    if rect is None:
        return False
    left, top, width, height = rect
    seed = _ptr_load_seed(info)
    if seed is not None:
        state["ptr_x"], state["ptr_y"] = seed
        state["ptr_calibrated"] = True
        log(f"[指针] 首次移动：续接上次落点 ({seed[0]:.0f},{seed[1]:.0f})")
        return True
    near = CONFIG.get("pointer_first_move_near_px", (60, 150))
    try:
        dist = _rand_s(near)
    except Exception:
        dist = 100.0
    angle = random.uniform(0.0, math.tau)
    sx = tx + math.cos(angle) * dist
    sy = ty + math.sin(angle) * dist
    sx = min(max(sx, left + 2), left + width - 2)
    sy = min(max(sy, top + 2), top + height - 2)
    state["ptr_x"], state["ptr_y"] = float(sx), float(sy)
    log(f"[指针] 首次移动：无历史落点 → 从 ({sx:.0f},{sy:.0f}) 附近滑入"
        f"（偏置 {dist:.0f}px）")
    return True


def _ptr_jitter(state, cx: float, cy: float, rect, frame, arrive_px: float) -> None:
    """到位后的静止微抖：幅度不超过到点阈值一半，避免来回震荡。"""
    amp = float(CONFIG.get("pointer_jitter_px", 1.0))
    if amp <= 0:
        return
    amp = min(amp, max(0.2, arrive_px * 0.5))
    # 抖动周期右偏（区间配置；旧标量仍兼容），刷新节奏不再是固定网格
    _jspec = CONFIG.get("pointer_jitter_ms", (90, 160))
    if isinstance(_jspec, (list, tuple)) and len(_jspec) >= 2:
        period = max(0.03, _rand_ms(_jspec))
    else:
        period = max(0.03, float(_jspec) / 1000.0)
    now = time.monotonic()
    if now - float(state.get("ptr_jitter_at") or 0.0) < period:
        return
    state["ptr_jitter_at"] = now
    mouse = globals().get("ms")
    if mouse is None:
        return
    jx = cx + random.uniform(-amp, amp)
    jy = cy + random.uniform(-amp, amp)
    try:
        if mouse.move_to_screen(int(round(jx)), int(round(jy)), rect, frame,
                                **_um_move_kwargs()):
            state["ptr_x"], state["ptr_y"] = jx, jy
    except Exception:
        pass


def _ptr_click_nudge(state, info) -> None:
    """点击前随机微移 1~3px，模拟真人按下时指位的轻微变化。"""
    mouse = globals().get("ms")
    if mouse is None:
        return
    if float(CONFIG.get("pointer_jitter_px", 1.0)) <= 0:
        return
    rect = _ptr_client_rect(info)
    if rect is None:
        return
    try:
        cx = float(state.get("ptr_x"))
        cy = float(state.get("ptr_y"))
    except (TypeError, ValueError):
        return
    move_px = CONFIG.get("pointer_click_move_px", (1.0, 3.0))
    try:
        dist = _rand_s(move_px)
    except Exception:
        dist = 2.0
    angle = random.uniform(0.0, math.tau)
    nx = cx + math.cos(angle) * dist
    ny = cy + math.sin(angle) * dist
    left, top, width, height = rect
    nx = min(max(nx, left + 1), left + width - 2)
    ny = min(max(ny, top + 1), top + height - 2)
    frame = info.get("frame_size") if isinstance(info, dict) else None
    try:
        if mouse.move_to_screen(int(round(nx)), int(round(ny)), rect, frame,
                                **_um_move_kwargs()):
            state["ptr_x"], state["ptr_y"] = nx, ny
            _ptr_trail_add(state, nx, ny)
    except Exception:
        pass


def _ptr_step(state, tx: float, ty: float, info) -> bool:
    """朝屏幕目标推进一步（≤pointer_step_max_px），返回 True=已到达。

    关闭 pointer_smooth_enabled 时退化为旧行为（一次性到位）。
    """
    mouse = globals().get("ms")
    if mouse is None:
        return False
    rect = _ptr_client_rect(info)
    if rect is None:
        return False
    frame = info.get("frame_size") if isinstance(info, dict) else None
    if not CONFIG.get("pointer_smooth_enabled", True):
        ok = bool(mouse.move_to_screen(int(round(tx)), int(round(ty)), rect,
                                      frame, **_um_move_kwargs()))
        if ok:
            state["ptr_x"], state["ptr_y"] = float(tx), float(ty)
            _ptr_save(state, info)
            _ptr_trail_add(state, tx, ty)
        return ok
    if not _ptr_ensure(state, tx, ty, info):
        return False
    # 手部微停顿：推进中偶尔短暂停一下（右偏时长），避免匀速连滑
    _pnow = time.monotonic()
    if _pnow < float(state.get("ptr_pause_until") or 0.0):
        return False
    cx = float(state.get("ptr_x"))
    cy = float(state.get("ptr_y"))
    tx, ty = float(tx), float(ty)
    dx, dy = tx - cx, ty - cy
    dist = math.hypot(dx, dy)
    # 目标跳动较大时重抽弧线方向与到点阈值；小幅更新沿用同一条轨迹参数
    last = state.get("ptr_last_target")
    retarget = max(1.0, float(CONFIG.get("pointer_curve_retarget_px", 40.0)))
    if (not isinstance(last, (list, tuple)) or len(last) < 2
            or math.hypot(tx - float(last[0]), ty - float(last[1])) > retarget):
        state["ptr_last_target"] = (tx, ty)
        # 大幅换向枢轴（自 InputCore 转身结构吸收）：新方向与上一步移动方向
        # 相反且剩余距离大时，先停一拍再转向，不出现"丝滑折返"。
        # 先更新 last_target 再 return，保证枢轴只停一次，不会每帧重复触发。
        prev_dir = state.get("ptr_dir")
        if (CONFIG.get("human_enabled", True)
                and isinstance(prev_dir, (list, tuple)) and len(prev_dir) == 2
                and dist > float(CONFIG.get("pointer_turn_min_dist_px", 40.0))
                and (float(prev_dir[0]) * dx + float(prev_dir[1]) * dy) < 0.0):
            state["ptr_pause_until"] = _pnow + _rand_ms(
                CONFIG.get("pointer_turn_windup_ms", (20, 60)))
            return False
        curve_max = max(0.0, float(CONFIG.get("pointer_curve_px", 14.0)))
        state["ptr_curve"] = random.uniform(-curve_max, curve_max)
        # 到点阈值也随机化（真人每次"停手"的精确度并不一致）
        arrive_base = max(0.5, float(CONFIG.get("pointer_arrive_px", 2.0)))
        arrive_jit = max(0.0, float(CONFIG.get("pointer_arrive_jitter_px", 1.0)))
        if arrive_jit > 0:
            arrive_base = min(4.0, max(0.5,
                                arrive_base + random.uniform(-arrive_jit, arrive_jit)))
        state["ptr_arrive_px"] = arrive_base
    arrive_px = float(state.get("ptr_arrive_px") or 0.0)
    if arrive_px <= 0:
        arrive_px = max(0.5, float(CONFIG.get("pointer_arrive_px", 2.0)))
    if dist <= arrive_px:
        # 已到位：静止微抖，避免光标完全钉死（幅度不超过到点阈值一半）
        _ptr_jitter(state, cx, cy, rect, frame, arrive_px)
        _ptr_save(state, info)
        return True
    # 速度模型：比例控制 + 远距离加速 + ±15% 随机
    step_max = max(1.0, float(CONFIG.get("pointer_step_max_px", 40.0)))
    if dist > float(CONFIG.get("pointer_boost_px", 240.0)):
        step_max = max(step_max, float(CONFIG.get("pointer_boost_step_px", 80.0)))
    step_min = max(1.0, float(CONFIG.get("pointer_speed_min_px", 6.0)))
    step = min(step_max, max(step_min, dist * 0.35))
    if CONFIG.get("human_enabled", True) and CONFIG.get("human_lognorm_enabled", True):
        step_factor = max(0.70, _human_hold_s(1.0, sigma=0.15, max_s=1.60))
    else:
        step_factor = random.uniform(0.85, 1.15)
    # 高速自然过冲（自 InputCore 落点过冲吸收）：快速接近时偶尔"刹车不及"
    # 越过目标 10~40%，下一帧由比例控制自然拉回，不做显式回拉动作。
    prev_step = float(state.get("ptr_last_step_px") or 0.0)
    _ov_p = (float(CONFIG.get("pointer_fast_overshoot_prob", 0.12))
             if (CONFIG.get("human_enabled", True)
                 and CONFIG.get("human_lognorm_enabled", True)) else 0.0)
    if (_ov_p > 0 and dist > 12.0 and prev_step >= 25.0
            and random.random() < _ov_p):
        step = dist * random.uniform(1.10, 1.40)
    else:
        step = min(dist, step * step_factor)
    state["ptr_last_step_px"] = step
    ux, uy = dx / dist, dy / dist
    # 轨迹弧线：朝向随机偏转，偏转角随剩余距离收敛（近目标回到直线）
    curve = float(state.get("ptr_curve") or 0.0)
    if curve:
        ang = math.atan2(curve * min(1.0, dist / 160.0), 160.0)
        ca, sa = math.cos(ang), math.sin(ang)
        ux, uy = ux * ca - uy * sa, ux * sa + uy * ca
    nx = cx + ux * step
    ny = cy + uy * step
    if not mouse.move_to_screen(int(round(nx)), int(round(ny)), rect, frame,
                                **_um_move_kwargs()):
        return False
    state["ptr_x"], state["ptr_y"] = nx, ny
    state["ptr_dir"] = (ux, uy)      # 方向历史：供大幅换向枢轴判定
    _ptr_trail_add(state, nx, ny)
    # 推进中低频"手部微停顿"：右偏时长，节奏不再是匀速连滑
    if (CONFIG.get("human_enabled", True)
            and random.random() < float(CONFIG.get("pointer_micro_pause_prob", 0.08))):
        state["ptr_pause_until"] = time.monotonic() + _rand_ms(
            CONFIG.get("pointer_micro_pause_ms", (30, 80)))
    if math.hypot(float(tx) - nx, float(ty) - ny) <= arrive_px:
        _ptr_save(state, info)
        return True
    return False


def _ptr_goto(state, tx: float, ty: float, info, *, click: bool = False,
              timeout_s: float | None = None) -> bool:
    """阻塞推进到目标（ESC 后点击/预热用）；到位后按拟人化点击。"""
    if timeout_s is None:
        timeout_s = float(CONFIG.get("pointer_click_timeout_s", 0.6))
        tj = max(0.0, float(CONFIG.get("pointer_click_timeout_jitter_s", 0.2)))
        if tj > 0:
            timeout_s = max(0.15, timeout_s + random.uniform(-tj, tj))
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    arrived = False
    while True:
        arrived = _ptr_step(state, tx, ty, info)
        if arrived or time.monotonic() >= deadline:
            break
        time.sleep(0.008)
    if click:
        mouse = globals().get("ms")
        if mouse is None:
            return False
        _ptr_click_nudge(state, info)
        mouse.click("left", **_um_click_kwargs())
    if not arrived:
        log(f"[指针] 未在 {timeout_s:.2f}s 内到位（目标 ({tx:.0f},{ty:.0f})），仍继续")
    return arrived


def _ptr_region(info):
    """可用于落点的屏幕矩形 (x1, y1, x2, y2)：识别区 ∩ 客户区，按 margin 内缩。

    识别区取宿主 recognized_rect：屏幕源直接用，camera/lkvm 源按
    client_rect+frame_size 换算到屏幕。取不到识别区时退回客户区内缩。
    """
    rect = _ptr_client_rect(info)
    if rect is None:
        return None
    left, top, width, height = rect
    margin = float(CONFIG.get("um_esc_click_region_margin_px", 8.0))
    # 客户区内缩后作为最终兜底边界
    cl, ct = left + margin, top + margin
    cr, cb = left + width - margin, top + height - margin
    if cr <= cl or cb <= ct:
        cl, ct, cr, cb = left + 1, top + 1, left + width - 1, top + height - 1
    region = (cl, ct, cr, cb)
    api = globals().get("screen")
    fn = getattr(api, "recognized_rect", None)
    if fn is not None:
        try:
            rx, ry, rw, rh = (float(v) for v in fn())
            if rw > 4 and rh > 4:
                cands = [(rx, ry, rx + rw, ry + rh)]      # 视为屏幕坐标
                frame = info.get("frame_size") if isinstance(info, dict) else None
                try:
                    fw, fh = float(frame[0]), float(frame[1])
                except (TypeError, ValueError, IndexError):
                    fw = fh = 0.0
                if fw > 1 and fh > 1:
                    sx = left + rx * width / fw           # 视为帧坐标 → 换算
                    sy = top + ry * height / fh
                    cands.append((sx, sy, sx + rw * width / fw,
                                  sy + rh * height / fh))
                for box in cands:
                    x1, y1 = max(box[0], cl), max(box[1], ct)
                    x2, y2 = min(box[2], cr), min(box[3], cb)
                    if x2 - x1 > 12 and y2 - y1 > 12:
                        region = (x1, y1, x2, y2)
                        break
        except Exception:
            pass
    return region


def _ptr_random_target(state, info, dist_key: str):
    """从当前指针位置在识别区内随机走一段，返回 ((x, y), 距离)。

    取不到区域返回 (None, 0.0)；随机多次都不落在区内时退回区域中心。
    """
    region = _ptr_region(info)
    if region is None:
        return None, 0.0
    x1, y1, x2, y2 = region
    try:
        px = float(state.get("ptr_x"))
        py = float(state.get("ptr_y"))
    except (TypeError, ValueError):
        px, py = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    move_px = CONFIG.get(dist_key, (30, 120))
    tries = max(1, int(CONFIG.get("um_esc_click_random_tries", 8)))
    for _ in range(tries):
        try:
            dist = _rand_s(move_px)
        except Exception:
            dist = 60.0
        angle = random.uniform(0.0, math.tau)
        nx = px + math.cos(angle) * dist
        ny = py + math.sin(angle) * dist
        if x1 <= nx <= x2 and y1 <= ny <= y2:
            return (nx, ny), dist
    return ((x1 + x2) / 2.0, (y1 + y2) / 2.0), 0.0


def _ptr_esc_target(state, info):
    """ESC 后点击的落点：识别区内、从当前指针位置随机走一段的那个点。"""
    return _ptr_random_target(state, info, "um_esc_click_move_px")


def _ptr_cursor_pos():
    """读系统光标当前位置（脚本与光标同机，注入会驱动系统光标）。

    返回 (x, y) 桌面绝对坐标；读不到/异常返回 (None, None)。
    串口协议本身只写不读，这里走的是 Windows 系统光标这一个旁路。
    """
    try:
        # POINT { long x; long y; } 用两个 c_long 数组承载，ctypes 自动按指针传
        buf = (ctypes.c_long * 2)()
        if ctypes.windll.user32.GetCursorPos(buf):
            return float(buf[0]), float(buf[1])
    except Exception:
        pass
    return None, None


def _ptr_calibrate_once(state, info) -> bool:
    """脚本启动即校准：把一个"可确定的点"设为远端光标起点。

    串口协议本身只写不读，但脚本与光标同机，系统光标位置 GetCursorPos
    可读（注入的绝对移动会驱动系统光标），所以默认从真实位置**平滑滑入**
    校准点，不再瞬移直达；GetCursorPos 不可用（异常/拿不到坐标）时才退回
    旧的一次性直达。绝对定位保证起点只影响轨迹形状、不影响最终落点。
    没有 client_rect 时返回 False，下个 tick 再试。
    """
    if not CONFIG.get("pointer_calib_on_start", True):
        return False
    if state.get("ptr_calibrated"):
        return False
    rect = _ptr_client_rect(info)
    if rect is None:
        return False
    # 已有可信起点（键鼠转发刚落盘的位置 / 上次落点）→ 直接续接，不再瞬移校准
    seed = _ptr_load_seed(info)
    if seed is not None:
        state["ptr_x"], state["ptr_y"] = seed
        state["ptr_calibrated"] = True
        _ptr_save(state, info)
        _ptr_trail_add(state, seed[0], seed[1])
        log(f"[指针] 启动续接：沿用键鼠转发/上次落点 ({seed[0]:.0f},{seed[1]:.0f})，"
            "跳过校准瞬移")
        return True
    region = _ptr_region(info)
    if region is None:
        return False
    mouse = globals().get("ms")
    if mouse is None:
        return False
    x1, y1, x2, y2 = region
    margin = max(0.0, float(CONFIG.get("pointer_calib_region_margin_px", 12.0)))
    bx1, by1 = min(x1 + margin, (x1 + x2) / 2.0), min(y1 + margin, (y1 + y2) / 2.0)
    bx2, by2 = max(x2 - margin, (x1 + x2) / 2.0), max(y2 - margin, (y1 + y2) / 2.0)
    cx = random.uniform(bx1, bx2)
    cy = random.uniform(by1, by2)
    # 首选：读系统光标真实位置作为滑入起点 → 走指针平滑层滑到校准点，
    # 与 UM 跟随同一套拟人轨迹（微步+弧线+减速），不再瞬移直达。
    _sx, _sy = _ptr_cursor_pos()
    if _sx is not None:
        state["ptr_x"], state["ptr_y"] = _sx, _sy
        state.pop("ptr_last_target", None)     # 新轨迹
        log(f"[指针] 启动校准：从系统光标位置 ({_sx:.0f},{_sy:.0f}) "
            f"平滑滑入 ({cx:.0f},{cy:.0f})")
        _ptr_goto(state, cx, cy, info, click=False)
        state["ptr_calibrated"] = True
        _ptr_save(state, info)
        _ptr_trail_add(state, cx, cy)
        if CONFIG.get("pointer_calib_click", False):
            try:
                mouse.click("left", **_um_click_kwargs())
            except Exception:
                pass
        return True
    # 兜底：读不到系统光标 → 退回旧的一次性直达（指令级拟人化）
    try:
        ok = mouse.move_to_screen(int(round(cx)), int(round(cy)), rect,
                                  info.get("frame_size"),
                                  **_um_move_kwargs_direct())
    except Exception as exc:
        log(f"[指针] 启动校准失败（下个 tick 重试）：{type(exc).__name__}: {exc}")
        return False
    if not ok:
        return False
    state["ptr_calibrated"] = True
    state["ptr_x"], state["ptr_y"] = float(int(round(cx))), float(int(round(cy)))
    _ptr_save(state, info)
    _ptr_trail_add(state, cx, cy)
    if CONFIG.get("pointer_calib_click", False):
        try:
            mouse.click("left", **_um_click_kwargs())
        except Exception:
            pass
    log(f"[指针] 启动校准（直达兜底）：识别区内随机点 ({cx:.0f},{cy:.0f}) "
        "已设为远端光标起点（只移动不点击）")
    return True


def _um_mouse_prewarm(state, info: dict) -> None:
    """shapes 每局第一次进入：点一下窗口正中心，抢远端窗口焦点。

    点击点固定取 UM 客户区的几何中心（宽高各一半），换算成屏幕坐标后
    经指针平滑走到位再点（与 UM 跟随共用同一套连续移动）；client_rect 缺失
    或无效时本局跳过，不猜屏幕坐标。预热失败只记日志，不影响本局跟随。
    """
    rect = info.get("client_rect")
    if not (isinstance(rect, (list, tuple)) and len(rect) >= 4):
        return          # 没有客户区就不猜屏幕坐标，本局跳过预热
    try:
        left, top = float(rect[0]), float(rect[1])
        width, height = float(rect[2]), float(rect[3])
        if width <= 1 or height <= 1:
            return
    except (TypeError, ValueError, IndexError):
        return
    try:
        if globals().get("ms") is None:
            return
        target = None
        dist = 0.0
        if CONFIG.get("um_prewarm_random", True):
            target, dist = _ptr_random_target(state, info, "um_prewarm_move_px")
        if target is None:
            # 关掉随机时保持旧行为：点客户区正中心
            cx, cy = width / 2.0, height / 2.0
            px = min(max(left + cx, left + 1), left + width - 1)
            py = min(max(top + cy, top + 1), top + height - 1)
            target = (px, py)
            where = "客户区中心"
        else:
            where = "识别区内随机移动"
        px, py = target
        _ptr_goto(state, px, py, info, click=True)
        log(f"[UM 鼠标] 预热点击={where} → screen=({px:.0f},{py:.0f})"
            + (f"（随机走 {dist:.0f}px）" if dist > 0 else ""))
    except Exception as exc:
        log(f"[UM 鼠标] 预热点击失败（不影响跟随）：{type(exc).__name__}: {exc}")


def _attack_mouse_csv_path() -> str:
    """攻击间隙鼠标日志：与 mouse_cursor_state.json 同目录（outputs/）。"""
    st_path = _ptr_state_path()
    if not st_path:
        return ""
    return os.path.join(os.path.dirname(st_path), "attack_mouse.csv")


def _attack_mouse_stat(state, dist: float, steps: int,
                       dur_ms: float, arrived: bool) -> None:
    """累计攻击期鼠标动作统计，按周期打一行（次数/距离/步数/耗时/未到位）。"""
    now = time.monotonic()
    st = state.get("atk_mouse_stat")
    if not isinstance(st, dict):
        st = {"at": now, "n": 0, "dist": 0.0, "max_dist": 0.0,
              "steps": 0, "dur": 0.0, "miss": 0}
        state["atk_mouse_stat"] = st
    st["n"] = int(st.get("n") or 0) + 1
    st["dist"] = float(st.get("dist") or 0.0) + float(dist)
    st["max_dist"] = max(float(st.get("max_dist") or 0.0), float(dist))
    st["steps"] = int(st.get("steps") or 0) + int(steps)
    st["dur"] = float(st.get("dur") or 0.0) + float(dur_ms)
    if not arrived:
        st["miss"] = int(st.get("miss") or 0) + 1
    period = max(1.0, float(CONFIG.get("attack_mouse_stat_s", 30.0)))
    if now - float(st.get("at") or now) < period:
        return
    n = max(1, int(st.get("n") or 0))
    _diag("[攻击鼠标] %.0fs：n=%d 均距=%.1fpx 最大=%.1fpx 均步数=%.1f "
        "均耗时=%.0fms 未到位=%d" % (
            period, n, float(st.get("dist") or 0.0) / n,
            float(st.get("max_dist") or 0.0),
            float(st.get("steps") or 0.0) / n,
            float(st.get("dur") or 0.0) / n, int(st.get("miss") or 0)))
    st.update({"at": now, "n": 0, "dist": 0.0, "max_dist": 0.0,
               "steps": 0, "dur": 0.0, "miss": 0})


def _attack_mouse_log(state, mm, kind: str, x0: float, y0: float,
                      x1: float, y1: float, dist: float, steps: int,
                      dur_ms: float, arrived: bool) -> None:
    """每次攻击期鼠标动作追加一行 CSV，供事后统计起点/落点/耗时/到位率。"""
    path = _attack_mouse_csv_path()
    if not path:
        return
    loc = getattr(mm, "locator", {}) or {}
    pid = loc.get("platform_id")
    track = state.get("attack_probe_track_id")
    try:
        need_header = not os.path.exists(path)
        with open(path, "a", encoding="utf-8", newline="") as fh:
            if need_header:
                fh.write("ts,mono,map_id,platform_id,phase,kind,x0,y0,x1,y1,"
                         "dist,steps,dur_ms,arrived,track_id\n")
            fh.write("%.3f,%.3f,%s,%s,%s,%s,%.1f,%.1f,%.1f,%.1f,%.1f,%d,%.0f,%d,%s\n" % (
                time.time(), time.monotonic(),
                str(loc.get("map_id") or ""),
                "" if pid is None else str(pid),
                str(state.get("fullmap_phase") or ""), str(kind),
                float(x0), float(y0), float(x1), float(y1), float(dist),
                int(steps), float(dur_ms), 1 if arrived else 0,
                "" if track is None else str(track)))
    except Exception:
        return
    _attack_mouse_stat(state, dist, steps, dur_ms, arrived)


def _attack_mouse_tick(state, snap, mm, now) -> None:
    """攻击间隙随机鼠标：一帧推进一步，不阻塞主循环。

    起点优先级：UM 最新 mouse 帧（screen_point，新鲜时作初始位置覆盖）→
    指针模型当前值 → 上次落盘落点（键鼠转发/上局落点）。
    只在没按住攻击键、没有纵向走位时推进；间隙结束立即落盘记录最终位置，
    目标保留，下一个间隙继续。
    """
    if not CONFIG.get("attack_mouse_enabled", True):
        return
    if state.get("jc_suppress") or globals().get("ms") is None:
        return

    # UM 帧：client_rect 用于屏幕换算；screen_point 只在新鲜时当初始位置
    um = _um_state()
    info = None
    fresh_seed = None
    if isinstance(um, dict) and um.get("_online"):
        mouse = um.get("mouse")
        if isinstance(mouse, dict) and _ptr_client_rect(mouse) is not None:
            info = mouse
            state["atk_mouse_info"] = mouse
            spt = mouse.get("screen_point")
            try:
                age = time.time() - float(mouse.get("ts") or 0.0)
            except (TypeError, ValueError):
                age = 1e9
            if (spt is not None
                    and age <= float(CONFIG.get("um_mouse_max_age_s", 0.5))):
                try:
                    fresh_seed = (float(spt[0]), float(spt[1]))
                except (TypeError, ValueError, IndexError):
                    fresh_seed = None
    if info is None:
        info = state.get("atk_mouse_info") or state.get("ptr_info")
    if info is None or _ptr_client_rect(info) is None:
        # UM 不在线（管道未连上）时没有 client_rect：以前这里直接跳过 → 鼠标
        # 整场没动过。屏幕抓取/本机 LKVM 都是本机桌面的绝对坐标，用主屏尺寸
        # 当兜底 client_rect，让「攻击间隙随机鼠标」照常工作。
        try:
            import ctypes
            _u = ctypes.windll.user32
            _sw, _sh = int(_u.GetSystemMetrics(0)), int(_u.GetSystemMetrics(1))
        except Exception:
            _sw = _sh = 0
        if _sw > 1 and _sh > 1:
            info = {"client_rect": [0, 0, _sw, _sh]}
            if not state.get("atk_mouse_fallback_logged"):
                state["atk_mouse_fallback_logged"] = True
                log("[攻击鼠标] UM 不在线：改用主屏 %d×%d 兜底" % (_sw, _sh))
    if info is None or _ptr_client_rect(info) is None:
        _n = time.monotonic()
        if _n - float(state.get("atk_mouse_no_rect_at") or 0.0) >= 5.0:
            state["atk_mouse_no_rect_at"] = _n
            log("[攻击鼠标] 跳过：没有 UM client_rect，无法换算屏幕坐标")
        return

    # 首次进入攻击接管：确定初始位置（UM 数据优先覆盖）
    if not state.get("atk_mouse_seeded"):
        state["atk_mouse_seeded"] = True
        seed = fresh_seed
        kind = "um_seed"
        if seed is None:
            seed = _ptr_load_seed(info)
            kind = "resume"
        old = (state.get("ptr_x"), state.get("ptr_y"))
        if seed is not None:
            state["ptr_x"], state["ptr_y"] = float(seed[0]), float(seed[1])
            state["ptr_calibrated"] = True
            state.pop("ptr_last_target", None)
            state.pop("ptr_dir", None)
            # 审计 C2（2026-12-19）：接管切换频繁时每次 seed 都重写落盘文件；
            # 距上次落盘 <5s 且位移 <20px 时跳过（指针状态已更新，落盘值仍是近值），
            # 避免每 1~2s 一次的无意义落盘与统计。
            _sv = state.get("atk_mouse_saved")
            _now2 = time.monotonic()
            _skip_save = False
            if (_sv is not None
                    and _now2 - float(_sv[0]) < 5.0
                    and math.hypot(float(seed[0]) - float(_sv[1]),
                                   float(seed[1]) - float(_sv[2])) < 20.0):
                _skip_save = True
            if not _skip_save:
                _ptr_save(state, info)
                state["atk_mouse_saved"] = (_now2, float(seed[0]), float(seed[1]))
            # 明细仅在 verbose 输出：接管频次高时（实测每 1~2s 一轮）这条会刷屏。
            if CONFIG.get("log_verbose") and not _skip_save:
                log("[攻击鼠标] 初始位置=%s (%.0f,%.0f)，原指针=%s" % (
                    "UM 上报" if kind == "um_seed" else "上次落点",
                    float(seed[0]), float(seed[1]),
                    "无" if old[0] is None else "(%.0f,%.0f)" % (
                        float(old[0]), float(old[1]))))
            if not _skip_save:
                _attack_mouse_log(state, mm, kind, float(seed[0]), float(seed[1]),
                                  float(seed[0]), float(seed[1]), 0.0, 0, 0.0, True)
        elif old[0] is None:
            log("[攻击鼠标] 无 UM 起点且无历史落点，跳过随机移动")
            return
        elif CONFIG.get("log_verbose"):
            log("[攻击鼠标] 沿用当前指针 (%.0f,%.0f)" % (
                float(old[0]), float(old[1])))

    # 攻击间隙判定：按住攻击键或纵向走位期间暂停推进（目标保留）
    target = state.get("atk_mouse_target")
    if bool(state.get("z_held")) or bool(state.get("atk_vertical_active")):
        if target is not None and not state.get("atk_mouse_paused_saved"):
            state["atk_mouse_paused_saved"] = True
            _ptr_save(state, info)      # 间隙结束也要记录最终位置
        return
    state["atk_mouse_paused_saved"] = False

    gap = CONFIG.get("attack_mouse_gap_s", (3.0, 12.0))
    try:
        gap_s = _rand_s(gap) if isinstance(gap, (list, tuple)) else float(gap)
    except Exception:
        gap_s = 1.2
    if target is None:
        if now < float(state.get("atk_mouse_due") or 0.0):
            return
        try:
            cx = float(state.get("ptr_x"))
            cy = float(state.get("ptr_y"))
        except (TypeError, ValueError):
            return
        wander = (random.random()
                  < float(CONFIG.get("attack_mouse_wander_prob", 0.15)))
        spec = (CONFIG.get("attack_mouse_wander_px", (20.0, 90.0)) if wander
                else CONFIG.get("attack_mouse_jitter_px", (1.0, 4.0)))
        try:
            dist = _rand_s(spec) if isinstance(spec, (list, tuple)) else float(spec)
        except Exception:
            dist = 2.0
        dist = max(0.5, float(dist))
        angle = random.uniform(0.0, math.tau)
        tx = cx + math.cos(angle) * dist
        ty = cy + math.sin(angle) * dist
        if CONFIG.get("attack_mouse_region_only", True):
            region = _ptr_region(info)
            if region is not None:
                x1, y1, x2, y2 = region
                tx = min(max(tx, x1), x2)
                ty = min(max(ty, y1), y2)
        state["atk_mouse_target"] = (float(tx), float(ty))
        state["atk_mouse_from"] = (cx, cy)
        state["atk_mouse_kind"] = "wander" if wander else "jitter"
        state["atk_mouse_started"] = now
        state["atk_mouse_steps"] = 0
        target = state["atk_mouse_target"]

    tx, ty = float(target[0]), float(target[1])
    steps = int(state.get("atk_mouse_steps") or 0)
    try:
        arrived = _ptr_step(state, tx, ty, info)
    except Exception as exc:
        state["atk_mouse_target"] = None
        state["atk_mouse_due"] = now + gap_s
        _log_once_platform("atk_mouse_err", "[攻击鼠标] 移动异常：%s" % exc)
        return
    state["atk_mouse_steps"] = steps + 1
    started = float(state.get("atk_mouse_started") or now)
    timeout = max(0.1, float(CONFIG.get("attack_mouse_move_timeout_s", 1.2)))
    if not arrived and (now - started) < timeout:
        return

    # 结束（到位/超时）：记录最终位置 + CSV
    try:
        fx = float(state.get("ptr_x"))
        fy = float(state.get("ptr_y"))
    except (TypeError, ValueError):
        fx, fy = tx, ty
    _ptr_save(state, info)
    _ptr_trail_add(state, fx, fy)
    from_pt = state.get("atk_mouse_from")
    if isinstance(from_pt, (list, tuple)) and len(from_pt) >= 2:
        x0, y0 = float(from_pt[0]), float(from_pt[1])
    else:
        x0, y0 = fx, fy
    _attack_mouse_log(state, mm, str(state.get("atk_mouse_kind") or "jitter"),
                      x0, y0, fx, fy, math.hypot(fx - x0, fy - y0),
                      int(state.get("atk_mouse_steps") or 0),
                      (now - started) * 1000.0, bool(arrived))
    state["atk_mouse_target"] = None
    state["atk_mouse_due"] = now + gap_s


def _um_mouse_tick(state) -> None:
    """消费 UM 最新一帧鼠标目标，用现有键鼠接口（物理输出）发送。

    - 每个 tick 只读文件里的最新一帧，旧帧直接丢弃、不排队、不补发；
    - 同一 seq 不重复发送；CLICK 用 action_id 去重；
    - MOVE：移动到 screen_point；CLICK：先移动到目标再左键单击，落点一致；
    - 进入新一局 shapes 时先做一次预热点击（也在脚本里发）。
    """
    if not CONFIG.get("um_mouse_enabled", True):
        return
    if globals().get("ms") is None:
        return
    um = _um_state()
    if not um or not um.get("_online"):
        return
    info = um.get("mouse")
    if not isinstance(info, dict) or not info.get("enabled", True):
        return
    # 脚本启动即校准：只移动不点击，把远端光标起点确定下来（需要 client_rect）。
    # 校准失败（UM 还没给客户区）时下个 tick 自动重试。
    _ptr_calibrate_once(state, info)
    if not um.get("running") or not um.get("in_minigame"):
        return
    # 超时强制收尾后的同一局：UM 可能还在报 shapes，不再转发它的鼠标，
    # 避免恢复挂机后远程光标/点击干扰走位。
    if (state.get("um_jc_force_hold")
            and _um_round_key(um) == state.get("um_jc_force_key")):
        return
    action = str(info.get("action") or "").upper()
    if action not in ("MOVE", "CLICK"):
        return
    try:
        seq = int(info.get("seq") or 0)
    except (TypeError, ValueError):
        seq = 0
    try:
        age = time.time() - float(info.get("ts") or 0.0)
    except (TypeError, ValueError):
        age = 1e9
    if age > float(CONFIG.get("um_mouse_max_age_s", 0.5)):
        return
    spt = info.get("screen_point")
    try:
        sx = int(round(float(spt[0])))
        sy = int(round(float(spt[1])))
    except (TypeError, ValueError, IndexError):
        return
    rect = info.get("client_rect")
    frame_size = info.get("frame_size")
    if not (isinstance(rect, (list, tuple)) and len(rect) >= 4):
        now = time.monotonic()
        if now - float(state.get("um_mouse_rect_err_at") or 0.0) >= 5.0:
            state["um_mouse_rect_err_at"] = now
            log("[UM 鼠标] 跳过：UM 未提供 client_rect，无法换算到目标机")
        return

    # 进入新一局 shapes：先点一下空白处抢焦点（每局一次）
    round_key = _um_round_key(um)
    if round_key is not None and round_key != state.get("um_mouse_round"):
        state["um_mouse_round"] = round_key
        state["um_mouse_click_id"] = 0
        state["um_mouse_target"] = None
        state["ptr_click_pending"] = None
        if CONFIG.get("um_mouse_prewarm_enabled", True):
            _um_mouse_prewarm(state, info)

    if action == "CLICK":
        try:
            action_id = int(info.get("action_id") or 0)
        except (TypeError, ValueError):
            action_id = 0
        if action_id and action_id == state.get("um_mouse_click_id"):
            state["um_mouse_seq"] = seq
            return
        state["um_mouse_click_id"] = action_id

    # 目标覆盖：新帧只更新目的地，由指针平滑分多帧推进；不排队、不补发。
    # seq=0 表示 UM 未提供序号，此时每帧都按新目标处理（与旧行为一致）。
    seq_new = (not seq) or seq != state.get("um_mouse_seq")
    if seq_new:
        state["ptr_info"] = info
        state["um_mouse_target"] = (float(sx), float(sy))
        if action == "CLICK":
            state["ptr_click_pending"] = time.monotonic()
        state["um_mouse_seq"] = seq
        _um_mouse_latency(state, max(0.0, age * 1000.0))
    target = state.get("um_mouse_target")
    if target is None:
        # 空闲（已到位且没有新目标）：让光标保持轻微微抖，不是完全钉死
        rect_idle = _ptr_client_rect(state.get("ptr_info") or info)
        if rect_idle is not None and state.get("ptr_x") is not None:
            idle_info = state.get("ptr_info") or info
            idle_arrive = float(state.get("ptr_arrive_px") or 0.0)
            if idle_arrive <= 0:
                idle_arrive = max(0.5, float(CONFIG.get("pointer_arrive_px", 2.0)))
            _ptr_jitter(state, float(state.get("ptr_x")),
                        float(state.get("ptr_y")), rect_idle,
                        idle_info.get("frame_size"), idle_arrive)
        return

    use_info = state.get("ptr_info") or info
    try:
        arrived = _ptr_step(state, float(target[0]), float(target[1]), use_info)
    except Exception as exc:
        now = time.monotonic()
        if now - float(state.get("um_mouse_err_at") or 0.0) >= 5.0:
            state["um_mouse_err_at"] = now
            log(f"[UM 鼠标] {action} ({sx},{sy}) 发送失败（不影响主循环）："
                f"{type(exc).__name__}: {exc}")
        return

    pending_at = state.get("ptr_click_pending")
    if arrived:
        state["um_mouse_target"] = None
        if pending_at is not None:
            state["ptr_click_pending"] = None
            try:
                ms.click("left", **_um_click_kwargs())
            except Exception as exc:
                now = time.monotonic()
                if now - float(state.get("um_mouse_err_at") or 0.0) >= 5.0:
                    state["um_mouse_err_at"] = now
                    log(f"[UM 鼠标] 点击失败（不影响主循环）："
                        f"{type(exc).__name__}: {exc}")
    elif pending_at is not None and (
            time.monotonic() - float(pending_at)
            >= float(CONFIG.get("pointer_click_timeout_s", 0.6))):
        # 点击不因走位卡住而丢：超时仍在当前落点点一下（与旧行为一致）
        state["um_mouse_target"] = None
        state["ptr_click_pending"] = None
        try:
            ms.click("left", **_um_click_kwargs())
        except Exception:
            pass


def _um_set_suppress(state, on: bool) -> None:
    """切换攻击/移动抑制；开启当帧立即停止挂机并松开所有已按住的键。

    抑制期间主循环只转发 UM 的鼠标数据；shapes 结束按完 ESC 后解除抑制，
    下一帧自动恢复挂机。
    """
    on = bool(on)
    if on == bool(state.get("jc_suppress")):
        return
    state["jc_suppress"] = on
    if on:
        log("[抑制] UM 报告测谎小游戏进行中 → 立刻停止挂机，只转发 UM 鼠标数据")
        # 用「硬释放」而不是普通 _release_inputs：四个方向键无条件补发 up，
        # 连点按/瞬移失败后没登记进 state 的残留键也一起清掉。
        _hard_release_move_keys(state, "测谎小游戏，立即停止挂机")
        # 取消所有在途挂机动作：抑制期间不发键，解除后也从干净的待机状态
        # 重新判断，不能带着旧锁定/瞬移/补跳/切层状态继续执行。
        _patrol_clear_lock(state, "测谎小游戏")
        for _key in ("patrol_tp_pending", "patrol_tp_last_seq",
                     "attack_lock", "atk_predict_xy", "plat_me",
                     "atk_mouse_target", "atk_mouse_paused_saved"):
            state[_key] = None
        state["plat_wait_after_jump"] = False
        state["atk_vertical_active"] = False
        state["atk_retreat"] = False
        state["converged"] = False
        state["dl_phase"] = "IDLE"
        state["dl_active_rope"] = None
        state["dl_tp_target"] = None
        state["dl_drop_no_rope"] = False
        state["dl_drop_shift_until"] = None
        state["dl_drop_shift_dir"] = None
        state["dl_tp_settle_until"] = None
        state["dl_tp_nudge_until"] = None
        state["dl_idle_wait_eff"] = None
        state["dl_hesitate_until"] = None
        state["rest_seq"] = None
        state["rest_wait_after_jump"] = False
        # 安全区拉回也一并取消；解除抑制后由主循环按最新位置重新判断。
        state["safety_returning"] = False
        state["safety_pull_dir"] = None
        state["safety_sync_at"] = None
        state["safety_pull_until"] = 0.0
    else:
        log("[抑制] 已解除（ESC 已按完）→ 恢复挂机")
        # 小游戏期间走的是 UM 鼠标转发，退出后可能残留“按住”的鼠标键。
        # 在手机游戏里这等价于虚拟摇杆一直被按住，角色会自己朝一个方向走，
        # 最终走出平台边沿掉下去（日志实测：小游戏后 10 分钟起，2 小时内
        # 反复从右边缘掉到 y=57.5，且期间脚本没有任何走位指令）。
        # 恢复挂机前把左右中键都补发一次抬起，清掉残留按键。
        mouse = globals().get("ms")
        if mouse is not None:
            for _btn in ("left", "right", "middle"):
                try:
                    mouse.up(_btn)
                except Exception:
                    pass


def _um_press_esc() -> bool:
    """按一次 ESC（拟人化 100~200ms 随机）；失败只记日志，由调用方继续收尾。"""
    if not CONFIG.get("jc_result_esc_enabled", True):
        return False
    key = str(CONFIG.get("jc_result_esc_key") or "esc")
    hold_ms = _tap_hold_ms()
    try:
        kb.down(key)
        sleep(hold_ms / 1000.0)
        kb.up(key)
        _diag(f"[拟人化] ESC 按住 {hold_ms:.0f}ms（随机）")
    except Exception as exc:
        try:
            kb.up(key)
        except Exception:
            pass
        log(f"[jc] shapes 结束，按 {key.upper()} 失败（仍继续解除抑制）："
            f"{type(exc).__name__}: {exc}")
        return False
    _diag(f"[jc] 已按 {key.upper()} 一次（按住 {hold_ms:.0f}ms）")
    return True


def _realme_click_point(state):
    """取 realme 的屏幕绝对坐标（点击用）：返回 ((x, y), 来源) 或 (None, '无')。

    优先用本局抑制前最后一次真值 realme（小游戏期间角色不会移动，位置不漂）；
    没有记忆时才读最新识别结果，避免拿小游戏里的误检去点。
    """
    mem = state.get("realme_mem") or {}
    try:
        box = mem.get("box")
        if box:
            return ((float(box[0]) + float(box[2])) / 2.0,
                    (float(box[1]) + float(box[3])) / 2.0), "记忆"
    except (TypeError, ValueError, IndexError):
        pass
    snap = _snapshot()
    if snap is not None:
        thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
        dets = _outer_class_dets(snap, REALME, thr)
        if dets:
            best = max(dets, key=lambda d: float(getattr(d, "conf", 0.0) or 0.0))
            try:
                cx, cy = best.screen_center
                return (float(cx), float(cy)), "实时"
            except (TypeError, ValueError, IndexError):
                pass
    return None, "无"


def _um_click_after_esc(state) -> bool:
    """按完 ESC 后：从 UM 结束时的指针位置，在识别区内随机走一段再点一次左键。

    落点不再瞄准 realme，而是「当前指针位置 → 识别区范围内随机方向+随机距离」
    的那个点，和 UM 跟随共用同一套指针平滑，保证整段移动连续、拟人化。
    拿不到 client_rect 时退回在当前光标位置点一下（旧兜底）。
    失败只记日志，不阻断收尾。
    """
    mouse = globals().get("ms")
    if mouse is None:
        log("[jc] ESC 后补左键点击跳过：运行环境未注入 ms 鼠标接口")
        return False
    um = _um_state()
    info = um.get("mouse") if isinstance(um, dict) else None
    rect = info.get("client_rect") if isinstance(info, dict) else None
    try:
        if isinstance(rect, (list, tuple)) and len(rect) >= 4:
            left, top = float(rect[0]), float(rect[1])
            width, height = float(rect[2]), float(rect[3])
            if width > 1 and height > 1:
                target = None
                dist = 0.0
                if CONFIG.get("um_esc_click_random_move", True):
                    target, dist = _ptr_esc_target(state, info)
                if target is None:
                    # 关掉随机移动时保持旧行为：点 realme（取不到则客户区中心）
                    point, source = _realme_click_point(state)
                    if point is not None:
                        cx, cy = point
                        where = f"realme 位置（来源={source}）"
                    else:
                        cx, cy = left + width / 2.0, top + height / 2.0
                        where = "屏幕中心（未取到 realme）"
                    cx = min(max(cx, left + 1), left + width - 1)
                    cy = min(max(cy, top + 1), top + height - 1)
                    target = (cx, cy)
                else:
                    where = "识别区内随机移动"
                cx, cy = target
                try:
                    sx0 = float(state.get("ptr_x"))
                    sy0 = float(state.get("ptr_y"))
                except (TypeError, ValueError):
                    sx0 = sy0 = None
                arrived = _ptr_goto(state, cx, cy, info, click=True)
                if sx0 is not None and dist > 0:
                    log(f"[jc] ESC 后从 ({sx0:.0f},{sy0:.0f}) 随机走 {dist:.0f}px "
                        f"到 ({cx:.0f},{cy:.0f}) 并点击（{where}，"
                        f"{'到位' if arrived else '超时仍点'}）")
                else:
                    log(f"[jc] ESC 后已在{where}移动并点击 ({cx:.0f},{cy:.0f})")
                return True
        mouse.click("left", **_um_click_kwargs())
        _diag("[jc] ESC 后补一次左键点击（无 client_rect，就在当前光标位置）")
        return True
    except Exception as exc:
        log(f"[jc] ESC 后补左键点击失败（不影响收尾）："
            f"{type(exc).__name__}: {exc}")
        return False
    return True


def _um_release(state, reason: str, end_round: bool = True) -> None:
    """收尾：解除抑制 + 结束录像（重复调用安全），不按 ESC。"""
    _um_set_suppress(state, False)
    if not state.get("jc_rec_stopped"):
        state["jc_rec_stopped"] = True
        _jc_rec_stop(reason)
    if end_round:
        state["um_jc_active"] = False
        state["um_jc_end_at"] = 0.0


def _um_enter_shapes(state, key, now: float) -> None:
    """进入 shapes：建立抑制；同一局（game_number/round_id）只提醒+开录一次。"""
    state["um_jc_active"] = True
    state["um_jc_started_at"] = now
    state["um_jc_round_key"] = key
    state["um_jc_timed_out"] = False
    state["um_jc_end_at"] = 0.0
    state["um_jc_esc_delay"] = 0.0
    state["um_jc_offline_at"] = None
    _um_set_suppress(state, True)
    if key is not None and key == state.get("um_jc_alert_key"):
        # 断线重连 / 状态文件重复：同一局已经提醒并开过录，只恢复抑制
        _diag(f"[jc] 同一局 {key} 重新进入 shapes → 不重复提醒/录像，仅恢复抑制")
        return
    state["um_jc_alert_key"] = key
    # 新一局：重置实际鼠标轨迹（从当前指针位置起），供主窗口识别区痕迹线
    # 从键鼠转发结束位置一路画到 OBS 结束后 ESC+随机移动点击路径。
    state["ptr_trail"] = []
    state["ptr_trail_flush_at"] = 0.0
    state["ptr_trail_session"] = time.time()
    try:
        if state.get("ptr_x") is not None and state.get("ptr_y") is not None:
            _ptr_trail_add(state, float(state["ptr_x"]), float(state["ptr_y"]))
    except Exception:
        pass
    if not CONFIG.get("jc_alert_enabled", True):
        return
    tag = f"{key[0]}/{key[1]}" if key else "未知"
    log(f"[提醒] UM 报告进入测谎小游戏（shapes，局 {tag}）→ 本局只提醒一次")
    _jc_rec_start(state, key)
    if CONFIG.get("jc_alert_sound", False):
        _jc_beep()
    if CONFIG.get("jc_alert_webhook", True):
        _jc_post_webhook(JC_ALERT_TEXT)


def _um_finish_shapes(state, key, now: float) -> None:
    """shapes 结束（含超时强制收尾）：按一次 ESC → 在 realme 位置点一下
    → 结束录像 → 解除抑制（同局只按一次）。"""
    if key is not None and key == state.get("um_jc_esc_key"):
        _um_release(state, "shapes 已结束（本局已按过 ESC）")
        return
    state["um_jc_esc_key"] = key
    tag = f"{key[0]}/{key[1]}" if key else "未知"
    log(f"[jc] 等待结束（局 {tag}）→ 按一次 "
        f"{str(CONFIG.get('jc_result_esc_key') or 'esc').upper()}")
    if _um_press_esc():
        sleep(_rand_s((0.10, 0.20)))   # 让弹窗先关闭再点，避免点到弹窗上
        _um_click_after_esc(state)
    _um_release(state, "按完 ESC")


def _um_jc_tick(state) -> None:
    """jc 状态机：唯一输入是 UM 状态文件（见 _um_state）。

    - active = connected && in_minigame && game_type=="shapes"；
    - 由假变真（边沿）：进入 shapes（抑制 + 提醒一次 + 开录）；
    - 由真变假且 UM 在线：先等约 4.5 秒（``jc_result_esc_delay_s``）再按一次 ESC
      → 在 realme 位置补一次左键点击 → 结束录像 → 解除抑制并恢复挂机；
    - UM 断线 / 状态文件超时：不按 ESC；shapes 期间先保持抑制等重连，
      超过 ``jc_um_disconnect_grace_s`` 宽限才解除抑制并结束录像；
    - shapes 超过 jc_um_shapes_max_s（默认 30s）：按「正常结束」强制收尾
      （ESC → 点一下 → 结束录像 → 解除抑制并恢复挂机），本局不再重复抑制，
      直到 UM 报 shapes 结束或换到新一局。
    """
    um = _um_state()
    online = bool(um and um.get("_online"))
    shapes = _um_is_shapes(um)
    now = time.monotonic()
    key = _um_round_key(um) if um else None

    # 租约/shapes 结束后的 ESC 倒计时：即使期间 shapes 又恢复（OBS 很快重新
    # 开始下一段/新一局），到点仍按一次 ESC——"OBS 指令没了之后按一下 ESC"。
    _end_at = float(state.get("um_jc_end_at") or 0.0)
    if state.get("um_jc_active") and online and _end_at > 0.0:
        _delay = float(state.get("um_jc_esc_delay") or 0.0)
        if _delay > 0.0 and now - _end_at >= _delay:
            _um_finish_shapes(state, key, now)
            return

    if shapes:
        # 本局已按超时强制收尾：UM 仍报 shapes 也不再抑制/开录，保持挂机
        if (state.get("um_jc_force_hold")
                and key == state.get("um_jc_force_key")):
            if state.get("jc_suppress") or _jc_rec_busy():
                _um_release(state, "shapes 超时已强制收尾（同一局不再抑制）")
            state["um_jc_active"] = False
            state["um_jc_end_at"] = 0.0
            return
        if state.get("um_jc_force_hold") and key != state.get("um_jc_force_key"):
            # 换到新一局：清掉上一局的超时标记，按正常流程重新抑制
            state["um_jc_force_hold"] = False
            state["um_jc_force_key"] = None
        if not state.get("um_jc_active"):
            _um_enter_shapes(state, key, now)
        _um_set_suppress(state, True)
        state["um_jc_offline_at"] = None
        if float(state.get("um_jc_end_at") or 0.0) > 0.0:
            # 正在等 ESC 倒计时时 shapes 又恢复：不取消倒计时（到点仍按 ESC），
            # 但超时计时从新一段重算，避免跨段累计 30s 误触发强制收尾。
            state["um_jc_started_at"] = now
        else:
            state["um_jc_end_at"] = 0.0
        if um.get("phase") and now - float(
                state.get("um_jc_last_log") or 0.0) >= 10.0:
            state["um_jc_last_log"] = now
            _diag(f"[jc] UM shapes 进行中（phase={um.get('phase')}，局 "
                  f"{(str(key[0]) + '/' + str(key[1])) if key else '?'}）")
        limit = max(1.0, float(CONFIG.get("jc_um_shapes_max_s", 30.0)))
        started = float(state.get("um_jc_started_at") or now)
        if now - started > limit and not state.get("um_jc_timed_out"):
            # 小游戏正常 20 秒左右：超时说明 UM 的 in_minigame 没翻 false 或卡住，
            # 直接按「正常结束」强制收尾，避免挂机被无限期锁死在抑制里。
            state["um_jc_timed_out"] = True
            state["um_jc_force_hold"] = True
            state["um_jc_force_key"] = key
            log(f"[jc] shapes 已持续 {now - started:.0f}s > {limit:g}s → 强制收尾："
                f"结束录像 → 按 "
                f"{str(CONFIG.get('jc_result_esc_key') or 'esc').upper()} → 恢复挂机")
            if not state.get("jc_rec_stopped"):
                state["jc_rec_stopped"] = True
                _jc_rec_stop("shapes 超时强制收尾")
            _um_finish_shapes(state, key, now)
        return

    if state.get("um_jc_force_hold"):
        # shapes 已经真正结束：清掉超时强制标记，下一局重新按正常流程抑制
        state["um_jc_force_hold"] = False
        state["um_jc_force_key"] = None

    if state.get("um_jc_active"):
        if online:
            state["um_jc_offline_at"] = None
            # shapes 刚结束：先等约 3~6.5 秒（可配）再按 ESC；期间继续抑制挂机
            end_at = float(state.get("um_jc_end_at") or 0.0)
            if end_at <= 0.0:
                delay = max(0.0, _rand_s(CONFIG.get("jc_result_esc_delay_s", 4.5), 4.5))
                state["um_jc_end_at"] = now
                state["um_jc_esc_delay"] = delay
                tag = f"{key[0]}/{key[1]}" if key else "未知"
                log(f"[jc] shapes 结束（局 {tag}）→ 等待 {delay:g}s 后按 "
                    f"{str(CONFIG.get('jc_result_esc_key') or 'esc').upper()}")
            else:
                delay = float(state.get("um_jc_esc_delay") or 0.0)
                if delay > 0.0 and now - end_at >= delay:
                    _um_finish_shapes(state, key, now)
        else:
            # 断线不等于测谎结束：先保持抑制等重连，超过宽限才放开挂机，
            # 避免把挂机按键打进仍在进行的 shapes 里。
            grace = max(0.0, float(CONFIG.get("jc_um_disconnect_grace_s", 30.0)))
            off_at = state.get("um_jc_offline_at")
            if off_at is None:
                state["um_jc_offline_at"] = now
                log(f"[jc] shapes 期间 UM 断线/状态超时 → 保持抑制，"
                    f"最多等 {grace:g}s 重连")
            elif now - float(off_at) >= grace:
                state["um_jc_offline_at"] = None
                log("[jc] UM 断线超过宽限 → 解除抑制并结束录像（不按 ESC）")
                _um_release(state, "UM 断线/状态文件超时（宽限已过）")
        state["um_jc_timed_out"] = False
        return

    if not online and (state.get("jc_suppress") or _jc_rec_busy()):
        # 抑制/录像还在但 UM 已经掉线（例如进入 shapes 后连接断了）
        log("[jc] UM 断线/状态文件超时 → 解除抑制并结束录像（不按 ESC）")
        _um_release(state, "UM 断线/状态文件超时")


def _is_realme_name(det_name) -> bool:
    """主角色识别：类别名中只要包含 realme（realme / realme_l / realme_r / realme_m）都算。"""
    return "realme" in str(det_name).strip().lower()


def _realme_facing_from_name(det_name):
    """按主界面配置解析后缀朝向；默认 _l=左、_m=右、_r=中间。

    只认最后一个下划线后的后缀（允许 l / r / m，以及 l1、r2 这类带数字的写法）。
    """
    name = str(det_name).strip().lower()
    if not _is_realme_name(name):
        return None
    _head, sep, tail = name.rpartition("_")
    if not sep or not tail or tail[0] not in ("l", "m", "r"):
        return None
    facing = str(CONFIG.get("realme_facing_" + tail[0], "none")).strip().lower()
    return facing if facing in ("left", "right", "middle") else None


def _class_match(det_name, spec):
    """类别名匹配：spec 以 `*` 结尾时按前缀匹配（monster* → monster / monster1…）。

    宿主把 `monster*` 展开成模型里的实际类别 id，脚本这里用同一条前缀规则再筛一次，
    两侧口径一致；换前缀只需改 key_config.json 的 monster_prefix。
    主角色（spec=realme）改为模糊匹配：包含 realme 即可，后缀只表示朝向。
    """
    name = str(det_name).strip().lower()
    spec = str(spec).strip().lower()
    if spec.endswith("*"):
        return name.startswith(spec[:-1])
    if spec == "realme" or _is_realme_name(spec):
        return _is_realme_name(name)
    return name == spec


def _outer_class_dets(snap, name, min_conf=None):
    """整块外层区域产出的某个类别（支持 monster* 前缀）的合格框。

    outer_zoom（realme 高分辨率放大区）的结果与 outer 同屏幕坐标系，一并纳入；
    zoom 分辨率更高更准，与其高度重叠（IoU>0.25）的 outer 框丢弃，避免同一
    主角两个框重复计分。monster 等类别天然不受影响（zoom 区只跑 realme 类）。
    """
    limit = MIN_CONF if min_conf is None else float(min_conf)
    out = []
    zoom = []
    for det in getattr(snap, "detections", ()) or ():
        det_zone = getattr(det, "zone", None)
        # 只认整块外层区域与 realme 放大区（旧版没有 zone 标记时也认）
        if det_zone and str(det_zone) not in ("outer", "outer_zoom"):
            continue
        if not _class_match(det.name, name):
            continue
        if det.conf < limit or not getattr(det, "screen_valid", False):
            continue
        if str(det_zone) == "outer_zoom":
            zoom.append(det)
        else:
            out.append(det)
    if not zoom:
        return out
    kept = [d for d in out
            if not any(_box_iou(d.screen_xyxy, z.screen_xyxy) > 0.25
                       for z in zoom)]
    return kept + zoom


def _tracked_monsters(snap, state):
    """03 §5~6：YOLO 检测→MOT→真实观测新鲜度硬门控，输出攻击可用框。"""
    raw = _outer_class_dets(snap, MONSTER)
    now = time.monotonic()
    seq = getattr(snap, "seq", None)
    stamp = seq if seq is not None else id(snap)
    tracker = state.get("monster_tracker")
    if tracker is None:
        from fullmap_tracking import MonsterTracker
        tracker = MonsterTracker(
            buffer_s=float(CONFIG.get("monster_tracker_buffer_ms", 120)) / 1000.0,
            assoc_px=float(CONFIG.get("monster_tracker_assoc_px", 65.0)))
        state["monster_tracker"] = tracker
    if state.get("monster_tracker_stamp") != stamp:
        detections = []
        for det in raw:
            try:
                x1, y1, x2, y2 = [float(v) for v in det.screen_xyxy]
            except (TypeError, ValueError):
                continue
            detections.append({"bbox": (x1, y1, x2 - x1, y2 - y1),
                               "score": float(getattr(det, "conf", 0.0)),
                               "name": str(getattr(det, "name", MONSTER))})
        _gen = state.get("fullmap_generation")
        state["monster_tracker_tracks"] = tracker.update(
            detections, now, generation=_gen)
        state["monster_tracker_stamp"] = stamp
    tracks = state.get("monster_tracker_tracks") or []
    max_age = float(CONFIG.get("attack_observation_max_age_ms", 500)) / 1000.0
    track_age = float(CONFIG.get("attack_track_max_age_ms", 300)) / 1000.0
    max_misses = int(CONFIG.get("attack_observation_max_misses", 2))
    out = []
    for track in tracks:
        if not track.is_fresh_for_attack(now, max_age, track_age, max_misses):
            continue
        x, y, w, h = track.bbox
        out.append(SimpleNamespace(
            name=track.name, conf=track.score, zone="outer", screen_valid=True,
            screen_xyxy=(x, y, x + w, y + h), screen_center=(track.cx, track.cy),
            track_id=track.track_id, last_update_ts=track.last_update_ts,
            last_track_ts=track.last_track_ts,
            consecutive_full_scan_misses=track.consecutive_full_scan_misses,
            is_fresh_for_attack=True))
    return out


def _facing_arbiter(state):
    arb = state.get("facing_arbiter")
    if arb is None:
        from fullmap_tracking import FacingArbiter
        arb = FacingArbiter()
        state["facing_arbiter"] = arb
    return arb


def _hardware_facing(state):
    """02 §4.3：本地物理方向键优先；无物理输入时使用本脚本实际按住方向。"""
    try:
        user32 = ctypes.windll.user32
        left = bool(user32.GetAsyncKeyState(0x25) & 0x8000)
        right = bool(user32.GetAsyncKeyState(0x27) & 0x8000)
        if left != right:
            return "left" if left else "right"
    except Exception:
        pass
    held = state.get("dir_held") or state.get("plat_dir")
    if held not in ("left", "right"):
        held = next((k for k in ("left", "right") if k in (state.get("dl_dirs") or ())), None)
    if held:
        return held
    # 刚下发转向命令的一小段时间，模型仍可能报旧朝向，沿用命令方向。
    if time.monotonic() - float(state.get("facing_cmd_at") or 0.0) < 0.3:
        facing = state.get("realme_facing")
        if facing in ("left", "right"):
            return facing
    return None


def _update_facing_arbiter(state, dets, seq=None):
    """YOLO 左右类别分数进入 02 §4.2；同一识别 seq 绝不累计两次。"""
    now = time.monotonic()
    arb = _facing_arbiter(state)
    hardware = _hardware_facing(state)
    if seq is not None and state.get("facing_arbiter_seq") == seq and hardware is None:
        return state.get("realme_facing_stable")
    scores = {"left": 0.0, "right": 0.0}
    for det in dets or ():
        facing = _realme_facing_from_name(getattr(det, "name", ""))
        if facing in scores:
            scores[facing] = max(scores[facing], float(getattr(det, "conf", 0.0) or 0.0))
    stable = arb.update(scores["left"], scores["right"], now=now, hardware=hardware)
    if seq is not None:
        state["facing_arbiter_seq"] = seq
    if stable in ("left", "right"):
        state["realme_facing_stable"] = stable
        state["realme_facing"] = stable
        state["realme_facing_at"] = now
    return stable


def _lock_attack_facing(state):
    facing = (state.get("attack_lock") or {}).get("key")
    if facing not in ("left", "right"):
        facing = _known_facing(state)
    now = time.monotonic()
    duration = max(0.0, float(CONFIG.get("attack_facing_lock_s", 0.45)))
    if facing in ("left", "right"):
        _facing_arbiter(state).lock(facing, now, duration)
        state["realme_facing_stable"] = facing
        state["realme_facing"] = facing
        state["realme_facing_at"] = now
    state["facing_lock_value"] = facing if facing in ("left", "right") else None
    state["facing_lock_until"] = max(float(state.get("facing_lock_until") or 0.0),
                                     now + duration)

def _realme_facing_now(state):
    """最近一次真值 realme 后缀给出的朝向（TTL 内），过期或未知返回 None。"""
    facing = state.get("realme_facing")
    if facing not in ("left", "right", "middle"):
        return None
    at = float(state.get("realme_facing_at") or 0.0)
    ttl = max(0.0, float(CONFIG.get("realme_facing_ttl_s", 1.5)))
    if at <= 0.0 or time.monotonic() - at > ttl:
        return None
    return facing


def _known_facing(state):
    """硬件/实际按键优先，其次攻击保护锁与最后稳定朝向；丢帧不清空方向。"""
    hardware = _hardware_facing(state)
    if hardware in ("left", "right"):
        return hardware
    if time.monotonic() < float(state.get("facing_lock_until") or 0.0):
        locked = state.get("facing_lock_value")
        if locked in ("left", "right"):
            return locked
    stable = state.get("realme_facing_stable")
    if stable in ("left", "right"):
        return stable
    return _realme_facing_now(state)


def _webhook_alert_async(text: str, tag: str) -> None:
    """webhook 发送丢到守护线程：3s 超时也不阻塞攻击/移动主循环。

    失败只补一条可见日志（精简日志里也保留），不影响主流程。
    """
    def _run():
        try:
            ok = _jc_post_webhook(text, tag)
        except Exception as exc:
            log(f"{tag} 企业微信发送异常（只记日志，不重试）："
                f"{type(exc).__name__}: {exc}")
            return
        if not ok:
            log(f"{tag} 企业微信发送失败（不影响主流程）")

    try:
        threading.Thread(target=_run, daemon=True, name="webhook-alert").start()
    except Exception as exc:
        log(f"{tag} 提醒线程启动失败（不影响主流程）：{type(exc).__name__}: {exc}")


def _attack_stall_detail(state, mm, mode) -> str:
    """给看门狗拼一句「卡在哪」：模式 + 当前阻塞原因 + 关键诊断值。"""
    mode = str(mode or state.get("active_mode") or "?")
    if state.get("jc_suppress"):
        return f"模式={mode}；测谎抑制中（等 shapes 结束）"
    parts = [f"模式={mode}"]
    if mm is None:
        parts.append("小地图无数据（宿主没在发布小地图）")
    elif getattr(mm, "me", None) is None:
        parts.append("小地图看不到角色（黄菱形）")
    last_snap = state.get("last_snap_ok_at")
    if last_snap:
        age = time.monotonic() - float(last_snap)
        if age >= float(CONFIG.get("snap_stall_warn_s", 5.0)):
            parts.append(f"识别无输出 {age:.0f}s")
    rp = str(state.get("rest_phase") or "grind")
    if rp in ("going", "resting"):
        parts.append(f"休息点={rp}")
    if mode == "patrol":
        parts.append("全图巡路未启用（空实现）")
    elif mode in ("dual_layer", "multi_layer"):
        parts.append(f"切层阶段={state.get('dl_phase') or '?'}")
        if mode == "multi_layer" and state.get("ml_level") is not None:
            parts.append(f"层号={state.get('ml_level')}"
                         f" 方向={state.get('ml_dir') or 'down'}")
        layer = state.get("dl_layer_stable")
        if layer:
            parts.append(f"当前层={layer}")
        if state.get("dl_no_monster_since") is not None:
            parts.append("同层无怪、在等切层")
    elif mode in ("platform", "platform_patrol"):
        center = None
        if mm is not None and isinstance(getattr(mm, "settings", None), dict):
            center = mm.settings.get("platform_center")
        if not center:
            center = CONFIG.get("platform_center")
        if not center:
            parts.append("未设置平台中心")
        elif state.get("converged") is False:
            parts.append("不在平台容错圈内（正在走回）")
    return "；".join(parts)


def _attack_stall_tick(state, snap, mm, mode) -> None:
    """长时间没攻击 / 识别没输出的看门狗：只写日志 + 企业微信，不恢复任何动作。"""
    now = time.monotonic()
    if state.get("last_attack_at") is None:
        state["last_attack_at"] = now
    if state.get("last_snap_ok_at") is None:
        state["last_snap_ok_at"] = now
    if now - _SCRIPT_START_AT < 10.0:
        # 启动宽限：模型/识别还没热起来，先不提醒，计时也从现在开始
        state["last_attack_at"] = now
        if snap is not None:
            state["last_snap_ok_at"] = now
        return
    jc = bool(state.get("jc_suppress"))
    if not jc and snap is not None:
        state["last_snap_ok_at"] = now
    # 长时间没攻击：超过阈值才记录（日志 + 企业微信），同一段只提醒一次
    warn_s = max(5.0, float(CONFIG.get("attack_stall_warn_s", 60.0)))
    idle = now - float(state["last_attack_at"])
    if idle < warn_s or state.get("attack_stall_alerted"):
        return
    state["attack_stall_alerted"] = True
    detail = _attack_stall_detail(state, mm, mode)
    log(f"[看门狗] 已 {idle:.0f}s 没有攻击：{detail}")
    _webhook_alert_async(
        f"【挂机提醒】已 {idle/60.0:.1f} 分钟没有攻击，可能卡住：{detail}",
        "[看门狗]")


def _jz_alert_scan(snap, state) -> None:
    """外层 YOLO 检出 jz*（卷轴）→ 企业微信提醒。

    规则：
    - 同一段连续出现只提醒一次（连续 2 帧看不到才算结束）；
    - 两次提醒至少间隔 jz_alert_cooldown_s（默认 30s，含重新出现的场景）；
    - 发送在线程里做，失败只记日志；精简日志保留一行触发记录。
    """
    if not CONFIG.get("jz_alert_enabled", True):
        return
    if snap is None or getattr(snap, "source", "screen") != "screen":
        return
    limit = CONFIG.get("jz_alert_min_conf", MIN_CONF)
    try:
        hits = _outer_class_dets(snap, JZ, limit)
    except Exception:
        return
    now = time.monotonic()
    if not hits:
        state["jz_absent"] = int(state.get("jz_absent", 0)) + 1
        if state["jz_absent"] >= 2:
            state["jz_active"] = False
        return
    state["jz_absent"] = 0
    if state.get("jz_active"):
        return
    state["jz_active"] = True
    last = float(state.get("jz_last_alert", 0.0))
    cool = max(0.0, float(CONFIG.get("jz_alert_cooldown_s", 30.0)))
    if last and now - last < cool:
        return
    state["jz_last_alert"] = now
    best = max(hits, key=lambda d: float(getattr(d, "conf", 0.0)))
    label = str(getattr(best, "name", JZ_PREFIX))
    conf = float(getattr(best, "conf", 0.0))
    text = str(CONFIG.get("jz_alert_text") or "出卷轴了！")
    if _jc_webhook_url():
        log(f"[卷轴] 检测到 {label}（conf {conf:.2f}）→ 触发企业微信提醒「{text}」")
        _webhook_alert_async(text, "[卷轴]")
    else:
        log(f"[卷轴] 检测到 {label}（conf {conf:.2f}）→ 未配置企业微信 webhook，本次仅记录")


def _away_alert_tick(state, mm, settings, mode, now, on_rope: bool = False) -> None:
    """离开挂机区域超过阈值 → 企业微信提醒一次（回到区域内自动重新计时）。

    离区判据：
    - 平台挂机 / 平台巡逻：黄菱形超出平台中心容错圈（没设平台中心则不判）；
    - 双层挂机：黄菱形 X 不在任何安全区内（安全区只对双层挂机生效）。
    小地图或黄菱形缺失时既不判断也不推进计时，避免识别断流造成误报。
    """
    if not CONFIG.get("away_alert_enabled", True):
        return
    me = _realme_me_pos(mm) if mm is not None else None
    # 黄菱形缺失、或宿主标记为「保持的旧位置」时不判断，也不推进/清零计时
    if me is None or bool(mm.me.get("stale")):
        return
    reason = None
    detail = ""
    if mode in ("platform", "platform_patrol"):
        pc = _platform_target(mm, settings)
        if pc is not None and not _me_in_platform_circle(mm, settings):
            reason = "容错圈"
            tol = max(1.0, float(settings.get("tolerance_px",
                                              CONFIG["tolerance_px"]) or 0.0))
            dist = math.hypot(me[0] - pc[0], me[1] - pc[1])
            detail = (f"dist={dist:.1f}px > tol={tol:.0f}px，"
                      f"me=({me[0]:.1f},{me[1]:.1f}) 中心=({pc[0]:.1f},{pc[1]:.1f})")
    elif mode in ("dual_layer", "multi_layer") and not on_rope:
        # 在绳子上时 X 由绳子决定，不算离开安全区
        zones = settings.get("safe_zones") if isinstance(settings, dict) else None
        _zmin, _zmax = _safe_zone_x_range(zones, me[1]) if zones else (None, None)
        if zones and (_zmin is None or not (_zmin <= me[0] <= _zmax)):
            reason = "安全区"
            detail = f"me_cx={me[0]:.1f} 不在任何安全区 X 区间内"
    if reason is None:
        if state.get("away_since") is None:
            state["away_inside_since"] = None
            return
        # 短暂回到区域（常见于容错圈边界抖动）不立刻清零，
        # 连续回到区域内满 away_alert_reset_s 才结束本段离开计时。
        reset_s = max(0.0, float(CONFIG.get("away_alert_reset_s", 3.0) or 0.0))
        inside_since = state.get("away_inside_since")
        if inside_since is None:
            state["away_inside_since"] = now
            return
        if now - float(inside_since) < reset_s:
            return
        state["away_since"] = None
        state["away_alerted"] = False
        state["away_inside_since"] = None
        _diag("[离区提醒] 回到挂机区域，离开计时清零")
        return
    state["away_inside_since"] = None
    delay = max(1.0, float(CONFIG.get("away_alert_after_s", 300.0) or 300.0))
    if state.get("away_since") is None:
        state["away_since"] = now
        state["away_alerted"] = False
        log(f"[离区提醒] 黄菱形离开{reason}（{detail}），"
            f"开始计时（连续超过 {delay:.0f}s 提醒）")
        return
    if state.get("away_alerted"):
        return
    elapsed = now - float(state["away_since"])
    if elapsed < delay:
        return
    state["away_alerted"] = True
    text = str(CONFIG.get("away_alert_text") or "离开挂机区域很久了！")
    if _jc_webhook_url():
        log(f"[离区提醒] 已离开{reason} {elapsed:.0f}s（{detail}）→ 企业微信「{text}」")
        _webhook_alert_async(text, "[离区]")
    else:
        log(f"[离区提醒] 已离开{reason} {elapsed:.0f}s（{detail}）→ 未配置企业微信 webhook，本次仅记录")



def _expand_box(box, rng):
    """按 上/下/左/右 像素外扩矩形（屏幕坐标）。"""
    x1, y1, x2, y2 = box
    return (x1 - float(rng.get("left", 0)), y1 - float(rng.get("up", 0)),
            x2 + float(rng.get("right", 0)), y2 + float(rng.get("down", 0)))


def _box_intersects(a, b) -> bool:
    """两个 (x1, y1, x2, y2) 矩形是否相交；边界接触（零面积重叠）也算相交。"""
    return (a[0] <= b[2] and a[2] >= b[0]
            and a[1] <= b[3] and a[3] >= b[1])


def _box_overlap_ratio(a, b) -> float:
    """a 与 b 的相交面积占 b 面积的比例（0~1）；非法输入返回 0。"""
    try:
        ax1, ay1, ax2, ay2 = (float(v) for v in a)
        bx1, by1, bx2, by2 = (float(v) for v in b)
    except (TypeError, ValueError):
        return 0.0
    inter = (max(0.0, min(ax2, bx2) - max(ax1, bx1))
             * max(0.0, min(ay2, by2) - max(ay1, by1)))
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    return inter / area_b if area_b > 0.0 else 0.0


def _realme_me_pos(mm):
    if mm is None or mm.me is None:
        return None
    try:
        return (float(mm.me["cx"]), float(mm.me["cy"]))
    except (KeyError, TypeError, ValueError):
        return None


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


def _realme_star_make_tpl(w=15, h=11):
    """生成合成五角星二值模板（与实测星形约 15x11 一致）。"""
    if not _IMAGING_OK:
        return None
    S = 8
    canvas = np.zeros((h * S, w * S), np.uint8)
    cx, cy = w * S / 2.0, h * S / 2.0
    rad_out = min(w, h) * S * 0.5
    rad_in = rad_out * 0.45
    pts = []
    for i in range(10):
        ang = -np.pi / 2 + i * np.pi / 5
        rad = rad_out if i % 2 == 0 else rad_in
        pts.append((cx + rad * np.cos(ang), cy + rad * np.sin(ang)))
    cv2.fillPoly(canvas, [np.array(pts, np.int32)], 255)
    return cv2.resize(canvas, (w, h), interpolation=cv2.INTER_AREA)


_RP_STAR_TPL = _realme_star_make_tpl()


def _realme_prior_geom(det):
    """取 realme 候选的屏幕框与几何量；框不可用返回 None。"""
    try:
        box = tuple(float(v) for v in det.screen_xyxy)
    except (TypeError, ValueError):
        return None
    x1, y1, x2, y2 = box
    w = x2 - x1
    h = y2 - y1
    if w <= 0.0 or h <= 0.0:
        return None
    return box, (x1 + x2) / 2.0, (y1 + y2) / 2.0, w, h


def _realme_prior_valid(candidates):
    """先做尺寸/长宽比硬筛，返回 [(det, box, cx, cy, w, h), ...]。"""
    out = []
    for det in candidates:
        geom = _realme_prior_geom(det)
        if geom is None:
            continue
        box, cx, cy, w, h = geom
        if w < _RP_SIZE_MIN or h < _RP_SIZE_MIN:
            continue
        if w > _RP_SIZE_MAX or h > _RP_SIZE_MAX:
            continue
        if not (_RP_ASPECT_MIN <= (w / h) <= _RP_ASPECT_MAX):
            continue
        out.append((det, box, cx, cy, w, h))
    return out


def _realme_prior_bootstrap(state, valid, cur_me, now):
    """锚点不存在时先收集高置信样本，用中位数建锚；收齐前 fail-open。"""
    boot = state.setdefault("rp_boot", [])
    best = max(valid, key=lambda t: float(getattr(t[0], "conf", 0.0)))
    conf = float(getattr(best[0], "conf", 0.0))
    if conf >= 0.45:
        boot.append({"cx": best[2], "cy": best[3], "w": best[4],
                     "h": best[5], "box": best[1], "conf": conf})
        if len(boot) > _RP_BOOT_FRAMES:
            boot.pop(0)
    if len(boot) < _RP_BOOT_FRAMES:
        # 收齐前 fail-open：沿用原有行为，不因置信度不足把真框挡掉；
        # 只用高置信样本参与建锚，避免第一帧假框把锚点带偏。
        return [best[0]], None
    mcx = sorted(r["cx"] for r in boot)[len(boot) // 2]
    mcy = sorted(r["cy"] for r in boot)[len(boot) // 2]
    mw = sorted(r["w"] for r in boot)[len(boot) // 2]
    mh = sorted(r["h"] for r in boot)[len(boot) // 2]
    anchor = {"cx": mcx, "cy": mcy, "w": mw, "h": mh,
              "box": (mcx - mw / 2.0, mcy - mh / 2.0,
                      mcx + mw / 2.0, mcy + mh / 2.0),
              "me": cur_me, "ts": now, "conf": conf}
    state["rp_boot"] = []
    _diag(f"[realme先验] 建立锚点：中心=({mcx:.0f},{mcy:.0f}) "
        f"尺寸={mw:.0f}x{mh:.0f}")
    return None, anchor


def _realme_star_frame_ctx():
    """抓一帧识别区域画面，返回 (frame_bgr, origin_x, origin_y)；失败返回 None。

    - 画面来自宿主 screen.grab_recognized()，尺寸等于识别区域；
    - origin 用于把检测框的屏幕绝对坐标换算到帧内坐标；
    - 任何异常都 fail-open（返回 None），不影响原有流程。
    """
    if not _IMAGING_OK:
        return None
    api = globals().get("screen")
    if api is None:
        return None
    fn_rect = getattr(api, "recognized_rect", None)
    fn_grab = getattr(api, "grab_recognized", None)
    if fn_rect is None or fn_grab is None:
        return None
    try:
        rx, ry, rw, rh = (int(v) for v in fn_rect())
        frame = fn_grab()
    except Exception:
        return None
    if frame is None or getattr(frame, "size", 0) == 0:
        return None
    if rw <= 0 or rh <= 0:
        return None
    return (frame, rx, ry)


def _realme_star_score(ctx, det):
    """候选框顶部"金色五角星"得分 0~1；找不到星返回 0（不扣分）。

    星位于圣诞树装的树尖，约在框内顶部中央；技能把身体糊成绿色时它仍可见。
    做法：金色掩膜 + 开运算分开"星"与"帽上黄点" + 合成五角星模板匹配。
    """
    if _RP_STAR_TPL is None:
        return 0.0
    frame, ox, oy = ctx
    xy = getattr(det, "screen_xyxy", None)
    if not xy:
        return 0.0
    try:
        sx1, sy1, sx2, sy2 = (float(v) for v in xy)
    except Exception:
        return 0.0
    x1, y1 = sx1 - ox, sy1 - oy
    x2, y2 = sx2 - ox, sy2 - oy
    bw, bh = x2 - x1, y2 - y1
    if bw < 16.0 or bh < 20.0:
        return 0.0
    H, W = frame.shape[:2]
    # ROI：框内顶部中央；向上扩 0.18h，容忍星被框上缘切掉一部分
    rx1 = int(max(0, x1 + bw * 0.10))
    rx2 = int(min(W, x2 - bw * 0.10))
    ry1 = int(max(0, y1 - bh * 0.18))
    ry2 = int(min(H, y1 + bh * 0.34))
    if rx2 - rx1 < 12 or ry2 - ry1 < 10:
        return 0.0
    roi = frame[ry1:ry2, rx1:rx2]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (15, 115, 125), (42, 255, 255))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, _RP_STAR_KERNEL)
    tw = max(6, int(round(bw * _RP_STAR_TPL_REL)))
    th = max(5, int(round(tw * float(_RP_STAR_TPL.shape[0]) / _RP_STAR_TPL.shape[1])))
    if tw >= mask.shape[1] or th >= mask.shape[0]:
        return 0.0
    tpl = cv2.resize(_RP_STAR_TPL, (tw, th), interpolation=cv2.INTER_AREA)
    res = cv2.matchTemplate(mask, tpl, cv2.TM_CCORR_NORMED)
    best = float(cv2.minMaxLoc(res)[1])
    if best < _RP_STAR_HIT:
        return 0.0
    return float(min(1.0, (best - _RP_STAR_HIT) / (1.0 - _RP_STAR_HIT)))


def _realme_name_tpl():
    """加载宿主保存的名字牌模板（二值掩膜 PNG）；没有则返回 None（不启用）。"""
    global _RP_NAME_TPL, _RP_NAME_TPL_LOADED
    if _RP_NAME_TPL_LOADED:
        return _RP_NAME_TPL
    _RP_NAME_TPL_LOADED = True
    try:
        if not _KEY_CONFIG_PATH:
            return None
        rid = str(CONFIG.get("realme_id") or "").strip() or "Sakalili"
        safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in rid)
        path = os.path.join(os.path.dirname(_KEY_CONFIG_PATH),
                            "realme_name_%s.png" % safe)
        if not os.path.exists(path):
            _diag("[realme名字] 未找到模板 %s，名字辅助信号不启用" % path)
            return None
        # cv2.imread 打不开含中文的路径，按字节读再解码
        tpl = cv2.imdecode(np.fromfile(path, dtype=np.uint8),
                           cv2.IMREAD_GRAYSCALE)
        if tpl is None or tpl.size == 0:
            return None
        _RP_NAME_TPL = tpl
        _diag("[realme名字] 已加载名字模板 %dx%d（%s）"
              % (tpl.shape[1], tpl.shape[0], os.path.basename(path)))
    except Exception as exc:
        _diag("[realme名字] 模板加载失败：%s" % exc)
        _RP_NAME_TPL = None
    return _RP_NAME_TPL


def _realme_name_score(ctx, det):
    """候选框正下方名字牌与模板的匹配度 0~1；不匹配返回 0（不扣分）。"""
    tpl = _realme_name_tpl()
    if tpl is None:
        return 0.0
    frame, ox, oy = ctx
    xy = getattr(det, "screen_xyxy", None)
    if not xy:
        return 0.0
    try:
        sx1, sy1, sx2, sy2 = (float(v) for v in xy)
    except Exception:
        return 0.0
    x1, y1 = sx1 - ox, sy1 - oy
    x2, y2 = sx2 - ox, sy2 - oy
    bw, bh = x2 - x1, y2 - y1
    if bw < 16.0 or bh < 20.0:
        return 0.0
    H, W = frame.shape[:2]
    cx = int((x1 + x2) / 2.0)
    # 名字牌位置不固定：在角色框上下/左右留余量后整片搜索
    by1 = int(max(0, y1 - 30))
    by2 = int(min(H, y2 + 45))
    bx1 = int(max(0, cx - 90))
    bx2 = int(min(W, cx + 90))
    if by2 - by1 < 8 or bx2 - bx1 < 20:
        return 0.0
    band = frame[by1:by2, bx1:bx2]
    gray = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(band, cv2.COLOR_BGR2HSV)
    mask = ((gray >= 190) & (hsv[:, :, 1] <= 80)).astype(np.uint8) * 255
    if tpl.shape[0] > mask.shape[0] or tpl.shape[1] > mask.shape[1]:
        return 0.0
    res = cv2.matchTemplate(mask, tpl, cv2.TM_CCORR_NORMED)
    best = float(cv2.minMaxLoc(res)[1])
    if best < _RP_NAME_HIT:
        return 0.0
    return float(min(1.0, (best - _RP_NAME_HIT) / (1.0 - _RP_NAME_HIT)))


def _realme_hat_tpl():
    """加载宿主截取的帽子局部彩色模板；未配置时返回 None。"""
    global _RP_HAT_TPL, _RP_HAT_TPL_LOADED
    if _RP_HAT_TPL_LOADED:
        return _RP_HAT_TPL
    _RP_HAT_TPL_LOADED = True
    try:
        if not _KEY_CONFIG_PATH:
            return None
        rid = str(CONFIG.get("realme_id") or "").strip() or "Sakalili"
        safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in rid)
        path = os.path.join(os.path.dirname(_KEY_CONFIG_PATH),
                            "realme_hat_%s.png" % safe)
        if not os.path.exists(path):
            _diag("[realme帽子] 未设置模板，按配置仅使用颜色或跳过")
            return None
        # 同上：中文路径需按字节读
        tpl = cv2.imdecode(np.fromfile(path, dtype=np.uint8),
                           cv2.IMREAD_COLOR)
        if tpl is None or tpl.size == 0:
            return None
        _RP_HAT_TPL = tpl
        _diag("[realme帽子] 已加载模板 %dx%d，HSV=%s"
              % (tpl.shape[1], tpl.shape[0], CONFIG.get("realme_hat_hsv") or "未设置"))
    except Exception as exc:
        _diag("[realme帽子] 模板加载失败：%s" % exc)
        _RP_HAT_TPL = None
    return _RP_HAT_TPL


def _realme_hat_hsv_mask(bgr, center):
    """按 HSV 中心值生成容差掩膜，色相按 0~179 环形距离处理。"""
    h, s, v = (int(x) for x in center)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    dh = np.abs(hsv[:, :, 0].astype(np.int16) - h)
    dh = np.minimum(dh, 180 - dh)
    mask = ((dh <= 14)
            & (hsv[:, :, 1].astype(np.int16) >= max(0, s - 80))
            & (hsv[:, :, 1].astype(np.int16) <= min(255, s + 80))
            & (hsv[:, :, 2].astype(np.int16) >= max(0, v - 80))
            & (hsv[:, :, 2].astype(np.int16) <= min(255, v + 80)))
    return mask.astype(np.uint8) * 255


def _realme_hat_score(ctx, det):
    """候选头顶区域的帽子模板/颜色得分 0~1；未配置或不匹配返回 0。"""
    tpl = _realme_hat_tpl()
    hsv_center = CONFIG.get("realme_hat_hsv") or []
    if tpl is None and len(hsv_center) != 3:
        return 0.0
    frame, ox, oy = ctx
    xy = getattr(det, "screen_xyxy", None)
    if not xy:
        return 0.0
    try:
        sx1, sy1, sx2, sy2 = (float(v) for v in xy)
    except Exception:
        return 0.0
    x1, y1 = sx1 - ox, sy1 - oy
    x2, y2 = sx2 - ox, sy2 - oy
    bw, bh = x2 - x1, y2 - y1
    if bw < 16.0 or bh < 20.0:
        return 0.0
    H, W = frame.shape[:2]
    rx1 = int(max(0, x1 - bw * 0.25))
    rx2 = int(min(W, x2 + bw * 0.25))
    ry1 = int(max(0, y1 - bh * 0.30))
    ry2 = int(min(H, y1 + bh * 0.55))
    if rx2 - rx1 < 16 or ry2 - ry1 < 12:
        return 0.0
    roi = frame[ry1:ry2, rx1:rx2]
    roi_mask = None
    if len(hsv_center) == 3:
        roi_mask = _realme_hat_hsv_mask(roi, hsv_center)

    if tpl is None:
        ratio = float(cv2.countNonZero(roi_mask)) / max(1, roi_mask.size)
        return float(min(0.6, max(0.0, (ratio - 0.015) / 0.20)))

    roi_gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    tpl_gray = cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY)
    tpl_mask = None
    if roi_mask is not None:
        tpl_mask = _realme_hat_hsv_mask(tpl, hsv_center)
        if cv2.countNonZero(tpl_mask) == 0:
            tpl_mask = None
    best_shape = -1.0
    best_color = -1.0
    for scale in (0.85, 1.0, 1.15):
        tw = max(6, int(round(tpl.shape[1] * scale)))
        th = max(4, int(round(tpl.shape[0] * scale)))
        if tw >= roi_gray.shape[1] or th >= roi_gray.shape[0]:
            continue
        gt = cv2.resize(tpl_gray, (tw, th), interpolation=cv2.INTER_AREA)
        value = float(cv2.minMaxLoc(
            cv2.matchTemplate(roi_gray, gt, cv2.TM_CCOEFF_NORMED))[1])
        if np.isfinite(value):
            best_shape = max(best_shape, value)
        if tpl_mask is not None:
            mt = cv2.resize(tpl_mask, (tw, th), interpolation=cv2.INTER_AREA)
            value = float(cv2.minMaxLoc(
                cv2.matchTemplate(roi_mask, mt, cv2.TM_CCORR_NORMED))[1])
            if np.isfinite(value):
                best_color = max(best_color, value)
    shape = min(1.0, max(0.0, (best_shape - _RP_HAT_SHAPE_HIT) / 0.45))
    if tpl_mask is None:
        return float(shape)
    color = min(1.0, max(0.0, (best_color - _RP_HAT_COLOR_HIT) / 0.50))
    return float(min(1.0, 0.70 * shape + 0.30 * color))


def _update_realme_facing_model(state, snap):
    """每帧从当前识别结果刷新 realme 模型姿态（只写 realme_facing_model）。

    爬绳/切层阶段原本只有攻击/巡逻路径才会调 `_remember_realme` 刷新姿态，
    状态会停留在爬绳前的旧值；到顶判定依赖“姿态=中间”，旧值超 TTL 后永远
    判不到顶。这里让双层挂机每帧读一次模型的 realme 后缀，保持姿态实时。
    """
    if snap is None:
        return
    try:
        thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
        dets = _outer_class_dets(snap, REALME, thr)
        if not dets:
            return
        best = max(dets, key=lambda d: float(getattr(d, "conf", 0.0)))
        facing = _realme_facing_from_name(getattr(best, "name", ""))
        if facing in ("left", "right", "middle"):
            state["realme_facing_model"] = facing
            state["realme_facing_model_at"] = time.monotonic()
        _update_facing_arbiter(state, dets, getattr(snap, "seq", None))
    except Exception:
        pass


def _realme_prior_filter(state, snap, candidates, mm):
    """用最近可信 realme 的屏幕位置做空间先验，剔除远处假框。

    - 锚点由高置信真值框学习；相机跟随时角色屏幕位置近似固定。
    - `realme_diamond_infer` 打开时才用黄菱形位移平移先验（沿用现有配置）。
    - 门限随黄菱形位移/锚点老化小幅放宽；远处候选连续稳定出现后重锚。
    - 锚点不可用、小地图缺失、候选全为空时 fail-open，不阻断原有流程。
    - 本函数不读取/写入宿主配置文件，只使用脚本内部常量。
    """
    if not _RP_ENABLED or not candidates:
        return candidates
    stamp = (getattr(snap, "seq", None), getattr(mm, "seq", None),
             len(candidates))
    if state.get("rp_stamp") == stamp and state.get("rp_result") is not None:
        return state["rp_result"]

    now = time.monotonic()
    cur_me = _realme_me_pos(mm)
    valid = _realme_prior_valid(candidates)
    if not valid:
        state["rp_stamp"] = stamp
        state["rp_result"] = []
        return []

    anchor = state.get("rp_anchor")
    if anchor and now - float(anchor.get("ts", 0.0)) > _RP_ANCHOR_TTL_S:
        _diag("[realme先验] 锚点超过 TTL，重新学习")
        anchor = None
        state["rp_anchor"] = None
        state["rp_boot"] = []

    if not anchor:
        booted, anchor = _realme_prior_bootstrap(state, valid, cur_me, now)
        if anchor is None:
            state["rp_stamp"] = stamp
            state["rp_result"] = booted
            return booted
        state["rp_anchor"] = anchor

    acx = float(anchor["cx"])
    acy = float(anchor["cy"])
    aw = max(1.0, float(anchor["w"]))
    ah = max(1.0, float(anchor["h"]))
    ame = anchor.get("me")
    mm_move = 0.0
    if cur_me is not None and ame is not None:
        mm_move = math.hypot(cur_me[0] - float(ame[0]),
                             cur_me[1] - float(ame[1]))
    # 注：横版相机跟随时角色屏幕位置近似固定，不再用黄点位移平移 acx/acy，
    # 仅保留上方的 mm_move 用来放宽 gate_x / gate_y，避免锚点被推飞到屏幕外。

    age = max(0.0, now - float(anchor.get("ts", 0.0)))
    extra = min(_RP_MM_MOVE_GAIN * mm_move + _RP_AGE_GAIN * age,
                _RP_GATE_MAX_EXTRA)
    gate_x = _RP_GATE_X + extra
    gate_y = _RP_GATE_Y + extra
    # 方案 3：切层期临时放大锚点门。爬绳/瞬移/下落时角色在识别区的屏幕位置
    # 会突然跳变，默认 ±100/110px 的门会把真实主角色当成"远处框"滤掉，
    # 表现为"YOLO 明明认到了，脚本过一会才认到"。
    if state.get("dl_phase") in ("JUMP_SWITCH_DOWN", "DROP_DOWN", "ALIGN"):
        gate_x = max(gate_x, 120.0)
        gate_y = max(gate_y, 130.0)
    if state.get("fullmap_phase") in ("EXECUTE", "VERIFY", "RECOVER"):
        gate_x = max(gate_x, 180.0)
        gate_y = max(gate_y, 220.0)
    # 把当前门控椭圆（中心 + 半径，采集帧坐标）留给宿主可视化
    state["rp_gate"] = (acx, acy, gate_x, gate_y)

    star_ctx = None
    if ((_RP_STAR_ENABLED or _RP_NAME_ENABLED
         or CONFIG.get("realme_hat_enabled", False)) and _IMAGING_OK
            and len(valid) >= _RP_STAR_MIN_CANDS):
        star_ctx = _realme_star_frame_ctx()

    scored = []
    for det, box, cx, cy, w, h in valid:
        size_ratio = max(w / aw, aw / w, h / ah, ah / h)
        if size_ratio > _RP_SIZE_RATIO_MAX:
            continue
        nx = abs(cx - acx) / gate_x
        ny = abs(cy - acy) / gate_y
        d2 = nx * nx + ny * ny
        conf = float(getattr(det, "conf", 0.0))
        star = 0.0
        if star_ctx is not None and _RP_STAR_ENABLED:
            try:
                star = _realme_star_score(star_ctx, det)
            except Exception:
                star = 0.0
        nam = 0.0
        if star_ctx is not None and _RP_NAME_ENABLED:
            try:
                nam = _realme_name_score(star_ctx, det)
            except Exception:
                nam = 0.0
        hat = 0.0
        if star_ctx is not None and CONFIG.get("realme_hat_enabled", False):
            try:
                hat = _realme_hat_score(star_ctx, det)
            except Exception:
                hat = 0.0
        score = (conf / (1.0 + d2)
                 / (1.0 + 0.35 * max(0.0, size_ratio - 1.0))
                 * (1.0 + _RP_STAR_WEIGHT * star)
                 * (1.0 + _RP_NAME_WEIGHT * nam)
                 * (1.0 + _RP_HAT_WEIGHT * hat))
        scored.append((d2 <= 1.0, score, det, box, cx, cy, w, h))

    in_gate = [s for s in scored if s[0]]
    if in_gate:
        # 主角框连续性优先：门内多个 realme 候选（他人同职业/宠物贴脸）时，
        # 先在与「上一帧选中框」IoU 匹配的候选里挑最高分；匹配不到才退回全体
        # 挑，避免两个候选来回跳、把别人当成主角。
        _prev = state.get("rp_pick_box")
        if _prev is not None:
            _matched = [s for s in in_gate if _box_iou(s[3], _prev) >= 0.25]
            if _matched:
                in_gate = _matched
        best = max(in_gate, key=lambda s: s[1])
        state["rp_pick_box"] = tuple(best[3])
        a = _RP_ANCHOR_SMOOTH
        anchor["cx"] = (1.0 - a) * acx + a * best[4]
        anchor["cy"] = (1.0 - a) * acy + a * best[5]
        anchor["w"] = (1.0 - a) * aw + a * best[6]
        anchor["h"] = (1.0 - a) * ah + a * best[7]
        anchor["box"] = (anchor["cx"] - anchor["w"] / 2.0,
                         anchor["cy"] - anchor["h"] / 2.0,
                         anchor["cx"] + anchor["w"] / 2.0,
                         anchor["cy"] + anchor["h"] / 2.0)
        anchor["ts"] = now
        anchor["conf"] = float(getattr(best[2], "conf", 0.0))
        state["rp_far"] = None
        state["rp_stamp"] = stamp
        state["rp_result"] = [best[2]]
        return [best[2]]

    # 画面中仅存在 1 个合理 realme 框且 conf >= 0.25 时直接快速重锚放行，
    # 不再被旧门控误杀或苦等 10 帧重锚。
    if len(valid) == 1:
        _vdet, _vbox, _vcx, _vcy, _vw, _vh = valid[0]
        _vconf = float(getattr(_vdet, "conf", 0.0))
        if _vconf >= 0.25:
            anchor["cx"], anchor["cy"] = float(_vcx), float(_vcy)
            anchor["w"], anchor["h"] = float(_vw), float(_vh)
            anchor["box"] = tuple(float(v) for v in _vbox)
            anchor["ts"] = now
            anchor["conf"] = _vconf
            anchor["me"] = cur_me
            state["rp_pick_box"] = tuple(float(v) for v in _vbox)
            state["rp_far"] = None
            state["rp_stamp"] = stamp
            state["rp_result"] = [_vdet]
            return [_vdet]

    if valid and now - float(state.get("rp_drop_log_at") or 0.0) >= 2.0:
        state["rp_drop_log_at"] = now
        _top = max(valid, key=lambda t: float(getattr(t[0], "conf", 0.0)))
        _diag("[realme先验] 过滤真值×%d（最高conf=%.2f 距锚点 dx=%.0f dy=%.0f > 门控 %.0f×%.0f）" % (
            len(valid), float(getattr(_top[0], "conf", 0.0)),
            abs(float(_top[2]) - acx), abs(float(_top[3]) - acy),
            gate_x, gate_y))

    # 门内没有候选：可能是角色真的跟着相机走到别处。优先挑“离旧锚点最近
    # 的可信候选”，连续稳定 N 帧才重锚；否则本帧不采用真值，交给原有兜底。
    far_cands = [v for v in valid
                 if float(getattr(v[0], "conf", 0.0)) >= _RP_REANCHOR_CONF]
    if far_cands:
        far_best = min(far_cands,
                       key=lambda t: math.hypot(t[2] - acx, t[3] - acy))
        far = state.get("rp_far")
        frame_key = (getattr(snap, "seq", None), getattr(snap, "ts", None))
        dt = max(0.0, min(0.5, now - float(far.get("ts", now)))) if far else 0.0
        dist = (math.hypot(far_best[2] - float(far.get("cx", far_best[2])),
                           far_best[3] - float(far.get("cy", far_best[3])))
                if far else 0.0)
        # 移动轨迹不能用固定 40px 判定同一点：按实际帧间隔允许合理位移，
        # 同时设上限，避免长时间漏帧后把任意远处候选重新接入。
        match_px = min(_RP_REANCHOR_MATCH_MAX_PX,
                       _RP_REANCHOR_MATCH_PX + _RP_REANCHOR_SPEED_PX_S * dt)
        if far and dist <= match_px:
            # 同一识别帧可能因小地图刷新重复进入，只按新 YOLO 帧累计。
            if far.get("frame_key") != frame_key:
                far["n"] = int(far.get("n", 0)) + 1
        else:
            far = {"n": 1, "start_cx": far_best[2], "start_cy": far_best[3]}
            state["rp_far"] = far
        far.update({"cx": far_best[2], "cy": far_best[3],
                    "w": far_best[4], "h": far_best[5],
                    "box": far_best[1], "det": far_best[0],
                    "ts": now, "frame_key": frame_key,
                    "match_px": match_px})
        need = (_RP_REANCHOR_FRAMES_MM if mm_move > 30.0
                else _RP_REANCHOR_FRAMES)
        net_move = math.hypot(far_best[2] - float(far.get("start_cx", far_best[2])),
                              far_best[3] - float(far.get("start_cy", far_best[3])))
        # 只有一个高置信候选、且确实形成移动轨迹时，5 帧即可重锚；
        # 静止候选仍沿用原来的 10 帧保护，不放宽静止假框。
        if (len(valid) == 1 and net_move >= 30.0
                and float(getattr(far_best[0], "conf", 0.0)) >= 0.65):
            need = min(need, _RP_REANCHOR_FAST_FRAMES)
        if far["n"] >= need:
            # 黄点方向一致性校验（realme_diamond_infer 开启且黄点明显移动时）：
            # 候选净位移方向与黄点位移方向相反 → 大概率是别人/假框，重置累计
            # 不重锚，落到门控兜底；同向/静止才放行。
            _dir_ok = True
            if (CONFIG.get("realme_diamond_infer", False)
                    and mm_move >= 20.0 and ame is not None and cur_me is not None):
                _mdx = float(cur_me[0]) - float(ame[0])
                _mdy = float(cur_me[1]) - float(ame[1])
                _cdx = float(far.get("cx", 0.0)) - float(far.get("start_cx", 0.0))
                _cdy = float(far.get("cy", 0.0)) - float(far.get("start_cy", 0.0))
                _dir_ok = (_mdx * _cdx + _mdy * _cdy) >= 0.0
            if _dir_ok:
                state["rp_anchor"] = {
                    "cx": far["cx"], "cy": far["cy"],
                    "w": far["w"], "h": far["h"], "box": far["box"],
                    "me": cur_me, "ts": now,
                    "conf": float(getattr(far["det"], "conf", 0.0)),
                }
                state["rp_far"] = None
                log(f"[realme先验] 远处候选连续 {far['n']} 帧稳定 → 重锚 "
                    f"({far['cx']:.0f},{far['cy']:.0f}) "
                    f"conf={float(getattr(far['det'], 'conf', 0.0)):.2f}")
                state["rp_stamp"] = stamp
                state["rp_result"] = [far["det"]]
                return [far["det"]]
            far["n"] = 0
            state["rp_far"] = far
            _diag("[realme先验] 远处候选位移方向与黄点相反，不重锚（防误选他人）")
    else:
        state["rp_far"] = None

    # 门控兜底：门内无候选、远处候选也没达到重锚条件时，不再直接返回空。
    # 爬绳/切层阶段角色快速位移，锚点门控容易把真实主角色当成“远处框”滤掉，
    # 表现为后期处理“主角色未识别”；此时信任模型给出的最高分框。
    # 非切层阶段只在 conf 足够高时接受，避免误检混入。
    if valid:
        best_fb = max(valid, key=lambda v: float(getattr(v[0], "conf", 0.0)))
        _in_switch = (
            state.get("dl_phase") in ("JUMP_SWITCH_DOWN", "DROP_DOWN", "ALIGN")
            or state.get("fullmap_phase") in ("EXECUTE", "VERIFY", "RECOVER")
        )
        if (_in_switch
                or float(getattr(best_fb[0], "conf", 0.0)) >= 0.35):
            # 门控兜底放行时同步重锚 rp_anchor（含全图巡路与非切层高分框），
            # 防止旧锚点滞留在远处导致下一帧 conf 略降就再次失明。
            state["rp_anchor"] = {
                "cx": best_fb[2], "cy": best_fb[3],
                "w": best_fb[4], "h": best_fb[5], "box": best_fb[1],
                "me": cur_me, "ts": now,
                "conf": float(getattr(best_fb[0], "conf", 0.0)),
            }
            state["rp_pick_box"] = tuple(float(v) for v in best_fb[1])
            state["rp_far"] = None
            _diag(f"[realme先验] 门内无候选，接受最高分候选 "
                  f"conf={float(getattr(best_fb[0], 'conf', 0.0)):.2f}（门控兜底）")
            state["rp_stamp"] = stamp
            state["rp_result"] = [best_fb[0]]
            return [best_fb[0]]

    if now - float(state.get("rp_reject_log", 0.0)) >= 2.0:
        state["rp_reject_log"] = now
        top_conf = max((float(getattr(v[0], "conf", 0.0)) for v in valid),
                       default=0.0)
        _diag(f"[realme先验] 排除远处框：门 ±{gate_x:.0f}/±{gate_y:.0f}px，"
              f"锚点=({acx:.0f},{acy:.0f})，最高 conf {top_conf:.2f}")
    state["rp_stamp"] = stamp
    state["rp_result"] = []
    return []


def _remember_realme(state, realme, mm, at_center: bool) -> None:
    """记住最后一次真值 realme 屏幕框 + 当时的黄菱形位置 + 类别后缀朝向。"""
    try:
        box = tuple(float(v) for v in realme.screen_xyxy)
    except (TypeError, ValueError):
        return
    facing = _realme_facing_from_name(getattr(realme, "name", ""))
    # 单独记录模型给出的姿态（不被按键覆盖）：主界面把 realme 的“中间”类别
    # 配置成爬绳动作，双层爬绳直接用它做“已上绳”的判据。按键写 realme_facing
    # 会把模型值盖成 left/right，所以这里另存一份。
    if facing:
        state["realme_facing_model"] = facing
        state["realme_facing_model_at"] = time.monotonic()
    # 原始模型姿态单独供爬绳使用；攻击朝向由带双门限/攻击锁的仲裁器输出，
    # 不在这里被单帧后缀直接覆盖。
    rec = {
        "box": box,
        "ts": time.monotonic(),
        "me": _realme_me_pos(mm),
        "conf": float(getattr(realme, "conf", 0.0)),
    }
    # 先用「上一帧记忆 + 本帧真值」这一对样本标定菱形比例，再覆盖记忆。
    _update_diamond_scale(state, rec)
    state["realme_mem"] = rec
    if at_center:
        state["realme_anchor"] = dict(rec)


def _realme_diamond_scale_now(state) -> tuple[float, str]:
    """黄菱形 1px 位移对应多少屏幕像素，返回 (比例, 来源)。

    优先用真值帧在线标定值（攒满样本后才启用），其次 CONFIG 固定值，
    最后 realme_diamond_scale_fallback（默认 2^mag）。
    """
    est = state.get("realme_diamond_scale_est")
    if est and int(state.get("realme_diamond_scale_n", 0)) >= 5:
        return float(est), "测得"
    fixed = float(CONFIG.get("realme_diamond_scale", 0.0) or 0.0)
    if fixed > 0:
        return fixed, "固定"
    return float(CONFIG.get("realme_diamond_scale_fallback", 16.0) or 16.0), "默认"


def _shift_box_by_diamond(state, box, dx, dy) -> tuple[tuple, float, str]:
    """按黄菱形位移平移屏幕框：只改中心，尺寸不变。返回 (框, 比例, 来源)。"""
    scale, src = _realme_diamond_scale_now(state)
    x1, y1, x2, y2 = (float(v) for v in box)
    return ((x1 + dx * scale, y1 + dy * scale,
             x2 + dx * scale, y2 + dy * scale), scale, src)


def _update_diamond_scale(state, rec) -> None:
    """用相邻两次真值样本在线标定「菱形 px → 屏幕 px」比例。

    只在黄点位移 ≥1.5px、屏幕位移 ≥4px 时采样（过滤量化噪声），
    EMA 0.15 平滑，比例夹在 2~40；攒满 5 个样本才让 _realme_diamond_scale_now
    采用该值，避免开局几个异常样本把兜底带偏。
    """
    prev = state.get("realme_mem") or {}
    if not prev.get("me") or not rec.get("me"):
        return
    if not prev.get("box") or not rec.get("box"):
        return
    ddx = float(rec["me"][0]) - float(prev["me"][0])
    ddy = float(rec["me"][1]) - float(prev["me"][1])
    dmove = math.hypot(ddx, ddy)
    if dmove < 1.5:
        return
    pb, cb = prev["box"], rec["box"]
    dsx = ((float(cb[0]) + float(cb[2])) - (float(pb[0]) + float(pb[2]))) / 2.0
    dsy = ((float(cb[1]) + float(cb[3])) - (float(pb[1]) + float(pb[3]))) / 2.0
    smove = math.hypot(dsx, dsy)
    if smove < 4.0:
        return
    ratio = smove / dmove
    if not (2.0 <= ratio <= 40.0):
        return
    old = state.get("realme_diamond_scale_est")
    new = ratio if old is None else float(old) * 0.85 + ratio * 0.15
    state["realme_diamond_scale_est"] = max(2.0, min(40.0, new))
    state["realme_diamond_scale_n"] = int(state.get("realme_diamond_scale_n", 0)) + 1
    if state["realme_diamond_scale_n"] == 5:
        _diag(f"[attack] 菱形反推比例已标定：黄点 1px ≈ "
              f"{state['realme_diamond_scale_est']:.1f} 屏幕px"
              f"（兜底值 {CONFIG.get('realme_diamond_scale_fallback', 16.0):g}）")


def _realme_fallback(state, mm, at_center: bool):
    """realme 丢失时的兜底，返回 (box, source, reason)。

    第一层：平台中心锚点 / 最后检出位置记忆（TTL 内，且黄菱形位移未超限）。
    第二层（默认开启）：用黄菱形位移平移锚点/记忆框（比例由真值帧在线标定）。
    """
    if not CONFIG.get("realme_fallback_enabled", True):
        return None, "无", "兜底已关闭"
    now = time.monotonic()
    ttl = max(0.0, float(CONFIG["realme_memory_ttl_s"]))
    max_move = max(0.0, float(CONFIG["realme_memory_max_me_px"]))
    cur_me = _realme_me_pos(mm)
    if cur_me is None:
        return None, "无", "小地图黄菱形不可用，锚点/记忆无法交叉校验"

    mem = state.get("realme_mem")
    anchor = state.get("realme_anchor")
    order = ([("锚点", anchor), ("记忆", mem)] if at_center
             else [("记忆", mem), ("锚点", anchor)])
    for name, rec in order:
        if not rec or not rec.get("me"):
            continue
        if now - float(rec.get("ts", 0.0)) > ttl:
            continue
        dx = cur_me[0] - float(rec["me"][0])
        dy = cur_me[1] - float(rec["me"][1])
        moved = math.hypot(dx, dy)
        if moved <= max_move:
            if CONFIG.get("realme_diamond_infer", False) and moved >= 0.5:
                shifted, scale, src = _shift_box_by_diamond(
                    state, rec["box"], dx, dy)
                return (shifted, name,
                        f"黄菱形位移 {moved:.1f}px≤{max_move:g}px，"
                        f"按 {scale:g}px/px（{src}）平移")
            return tuple(rec["box"]), name, f"黄菱形位移 {moved:.1f}px≤{max_move:g}px"

    if CONFIG.get("realme_diamond_infer", False):
        refs = [r for r in (mem, anchor) if r and r.get("me")
                and now - float(r.get("ts", 0.0)) <= ttl]
        if refs:
            ref = max(refs, key=lambda r: float(r.get("ts", 0.0)))
            dx = cur_me[0] - float(ref["me"][0])
            dy = cur_me[1] - float(ref["me"][1])
            ref_box, scale, src = _shift_box_by_diamond(state, ref["box"], dx, dy)
            return ref_box, "菱形反推", (f"菱形位移 ({dx:+.1f},{dy:+.1f})px × "
                                         f"{scale:g}（{src}）")

    return None, "无", f"锚点/记忆超过 {ttl:g}s 或黄菱形已走开"


def _realme_diag_text(snap, thr: float) -> str:
    """切换状态时附带的证据：阈值抖动、框丢失，还是框存在但不可用。

    旧实现只看「最高 conf」，conf 够高时一律写「框缺少屏幕坐标」，
    于是会出现「0 帧无合格框 + 高置信度框」的自相矛盾输出。
    这里按真实过滤链逐级判定，结论与原因一一对应。
    """
    hits = []
    for det in getattr(snap, "detections", ()) or ():
        if not _class_match(det.name, REALME):
            continue
        hits.append(det)
    if not hits:
        return "本帧没有任何 realme 框（框时有时无）"
    best = max(hits, key=lambda d: float(getattr(d, "conf", 0.0)))
    bconf = float(getattr(best, "conf", 0.0))
    if bconf < thr:
        return (f"本帧 realme 最高 conf {bconf:.2f} < 阈值 {thr:g}"
                "（置信度卡在阈值附近抖动）")
    strong = [d for d in hits if float(getattr(d, "conf", 0.0)) >= thr]
    no_region = [d for d in strong if getattr(d, "region", None) is None]
    if no_region:
        return (f"本帧 realme 最高 conf {bconf:.2f}（该框 region 为空 → 没有屏幕坐标；"
                "一般是抓取源/外层区域瞬时不可用）")
    bad_src = [d for d in strong
               if str(getattr(d, "source", "screen")) in ("none", "")]
    if bad_src:
        return (f"本帧 realme 最高 conf {bconf:.2f}（快照 source="
                f"{getattr(bad_src[0], 'source', '?')}，无抓取来源）")
    other_zone = [d for d in strong
                  if str(getattr(d, "zone", "") or "") not in ("", "outer", "outer_zoom")]
    if other_zone:
        return (f"本帧 realme 最高 conf {bconf:.2f}（来自 {other_zone[0].zone} 块，"
                "realme 只认 outer / outer_zoom 块）")
    return f"本帧 realme 最高 conf {bconf:.2f}（合格框本帧存在，但本帧未采用）"


def _held_realme_box(state, mm):
    """真值状态下短暂丢帧的续接框：TTL 内且黄菱形位移 ≤ 上限才有效。"""
    mem = state.get("realme_mem") or {}
    box = mem.get("box")
    rec_me = mem.get("me")
    if not box or not rec_me:
        return None
    ttl = max(0.0, float(CONFIG["realme_memory_ttl_s"]))
    if time.monotonic() - float(mem.get("ts", 0.0)) > ttl:
        return None
    cur_me = _realme_me_pos(mm)
    if cur_me is None:
        return None
    dx = cur_me[0] - float(rec_me[0])
    dy = cur_me[1] - float(rec_me[1])
    moved = math.hypot(dx, dy)
    if moved > max(0.0, float(CONFIG["realme_memory_max_me_px"])):
        return None
    # 菱形反推开启时，续接框跟着黄点平移，不再“钉死”在最后真值位置。
    if CONFIG.get("realme_diamond_infer", False) and moved >= 0.5:
        shifted, _scale, _src = _shift_box_by_diamond(state, box, dx, dy)
        return shifted
    return tuple(float(v) for v in box)


def _realme_resolve_impl(state, snap, truth, thr: float, mm, at_center: bool):
    """realme 来源状态机（滞回 + 跨帧续接），返回 (source, box, reason, used_truth)。

    - 真值状态下的空档最多续接 `realme_hold_frames` 个识别帧（默认 5≈1s）：
      继续用上一次真值框（菱形反推开启时按黄点位移平移），不切来源、不打日志；
      黄菱形位移超过 `realme_memory_max_me_px` 或超 TTL 立即失效；
    - 没有可续接的位置时，连续 `realme_switch_enter_frames` 帧无合格框才切兜底；
    - 兜底期间连续 `realme_switch_exit_frames` 帧都合格才恢复真值；
    - 只按识别帧（snap.seq）推进计数，小地图帧刷新不重复计数；
    - 状态切换只写一条日志（附本帧最高 conf 的诊断），不逐帧刷屏。
    """
    enter_n = max(1, int(CONFIG.get("realme_switch_enter_frames", 3)))
    exit_n = max(1, int(CONFIG.get("realme_switch_exit_frames", 2)))
    hold_n = max(enter_n, int(CONFIG.get("realme_hold_frames", 5)))
    seq = getattr(snap, "seq", None)
    has_truth = bool(truth)

    # 计数键用 (seq, ts)：宿主有两路发布者（YOLO 分域 / jc-only），
    # 各自的 seq 会撞号；只比 seq 会把新快照当成旧帧，出现「连续 0 帧」。
    stamp = (seq, getattr(snap, "ts", None))
    if state.get("realme_hyst_seq") != stamp:
        state["realme_hyst_seq"] = stamp
        if has_truth:
            state["realme_hit_run"] = int(state.get("realme_hit_run", 0)) + 1
            state["realme_miss_run"] = 0
        else:
            state["realme_miss_run"] = int(state.get("realme_miss_run", 0)) + 1
            state["realme_hit_run"] = 0

    hit_run = int(state.get("realme_hit_run", 0))
    miss_run = int(state.get("realme_miss_run", 0))
    cur = str(state.get("realme_state") or "truth")

    # 1) 真值可用：本来就是真值就直接用；兜底中则要连续命中够帧数才恢复
    if has_truth and (cur == "truth" or hit_run >= exit_n):
        best = max(truth, key=lambda d: float(getattr(d, "conf", 0.0)))
        box = tuple(float(v) for v in best.screen_xyxy)
        if cur != "truth":
            state["realme_state"] = "truth"
            _diag(f"[attack] {REALME} 来源=真值（连续 {hit_run} 帧检出，"
                f"conf {float(getattr(best, 'conf', 0.0)):.2f}）")
        return "真值", box, "", True

    # 2) 真值状态下的短暂丢帧：续接上一次真值位置（不切状态、不打日志）。
    #    这是「整帧 realme 消失」时避免反复刷屏的主要手段。
    if cur == "truth" and miss_run < hold_n:
        box = _held_realme_box(state, mm)
        if box is not None:
            return ("真值", box,
                    f"短暂丢帧，沿用上一次真值位置（连续 {miss_run} 帧）", False)

    # 3) 进入 / 维持兜底
    box, name, reason = _realme_fallback(state, mm, at_center)
    shown_miss = max(1, miss_run)      # 切兜底必然至少错过本帧，不写 0
    if box is not None:
        if cur != "fallback":
            state["realme_state"] = "fallback"
            _diag(f"[attack] {REALME} 丢失，改用{name}位置兜底（{reason}；"
                f"连续 {shown_miss} 帧无合格框，seq={seq}，"
                f"{_realme_diag_text(snap, thr)}）")
        return name, box, reason, False

    # 4) 兜底也不可用
    if cur != "none":
        state["realme_state"] = "none"
        _diag(f"[attack] {REALME} 不可用（{reason}；连续 {shown_miss} 帧无合格框，"
            f"seq={seq}，{_realme_diag_text(snap, thr)}）")
    return "无", None, reason, False


def _publish_realme_final(snap, source, box, truth, facing=None) -> None:
    """把状态机最终采用的主角色框回显给宿主；失败不影响识别。

    facing 一并回显：宿主预览的攻击范围直接用它，保证与脚本实际攻击同向。
    """
    try:
        if not _KEY_CONFIG_PATH:
            return
        xyxy = None
        if box is not None:
            reg = getattr(snap, "region", None)
            ox, oy = (float(reg[0]), float(reg[1])) if reg else (0.0, 0.0)
            xyxy = [float(box[0]) - ox, float(box[1]) - oy,
                    float(box[2]) - ox, float(box[3]) - oy]
        conf = 0.0
        if truth:
            conf = max(float(getattr(d, "conf", 0.0)) for d in truth)
        payload = {"ts": time.time(), "source": str(source),
                   "conf": conf, "xyxy": xyxy,
                   "facing": (facing if facing in ("left", "right", "middle")
                              else None)}
        path = os.path.join(os.path.dirname(_KEY_CONFIG_PATH),
                            "realme_final_selection.json")
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def _realme_resolve(state, snap, truth, thr: float, mm, at_center: bool):
    result = _realme_resolve_impl(state, snap, truth, thr, mm, at_center)
    source, box, _reason, used_truth = result
    _publish_realme_final(snap, source, box, truth if used_truth else None,
                          facing=_known_facing(state))
    return result


def _prune_attack_blacklist(state) -> int:
    """清掉过期的退避黑名单；有变化就递增版本号（让 probe 缓存失效）。"""
    bl = state.get("attack_blacklist") or []
    if not bl:
        return int(state.get("attack_blacklist_ver", 0))
    now = time.monotonic()
    live = [item for item in bl if float(item[1]) > now]
    if len(live) != len(bl):
        state["attack_blacklist"] = live
        state["attack_blacklist_ver"] = int(state.get("attack_blacklist_ver", 0)) + 1
    return int(state.get("attack_blacklist_ver", 0))


def _attack_blacklist_hit(state, mbox) -> bool:
    """怪物框中心是否落在退避黑名单内（距离 < attack_retreat_match_px）。"""
    if not CONFIG.get("attack_giveup_enabled", True):
        return False
    bl = state.get("attack_blacklist") or []
    if not bl:
        return False
    match_px = float(CONFIG.get("attack_retreat_match_px", 40))
    cx, cy = _box_center(mbox)
    now = time.monotonic()
    for item in bl:
        box, until = item[0], float(item[1])
        if until <= now:
            continue
        bx, by = _box_center(box)
        if math.hypot(cx - bx, cy - by) < match_px:
            return True
    return False


def _attack_probe(snap, state, mm=None, at_center: bool = False,
                  monster_filter=None, filter_key=None):
    """同一帧内的攻击判定（不跨帧）；同一 seq+小地图帧+黑名单版本复用缓存。

    规则：realme 框按 `attack_range_px` 向上/下/左/右外扩得到攻击范围，
    任意 monster 框与该范围**相交**就算「该按攻击键」（不再看怪物框中心）。
    边界接触（零面积重叠）也算命中，见 `_box_intersects`。
    realme 丢失时按「平台中心锚点 → 最后检出位置记忆 → 可选菱形反推」兜底。
    退避黑名单内的怪物位置会被跳过（不参与选中）。
    """
    bl_ver = _prune_attack_blacklist(state)
    seq = getattr(snap, "seq", None)
    mm_seq = getattr(mm, "seq", None)
    thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
    key = (seq, mm_seq, bl_ver, filter_key)
    if seq is not None and state.get("probe_key") == key:
        cached = state["probe"]
        if cached[0]:
            max_age = float(CONFIG.get("attack_observation_max_age_ms", 500)) / 1000.0
            if time.monotonic() - float(state.get("probe_at") or 0.0) > max_age:
                cached = (False, "真实攻击观测已超过 500ms", None, cached[3], [])
                state["probe"] = cached
                state["attack_box_kind"] = None
                state["attack_probe_track_id"] = None
        state["probe_diag"] = {
            "seq": seq, "source": state.get("probe_source") or "",
            "has": bool(cached[0]), "why": cached[1],
            "mbox": cached[2], "rbox": cached[3],
            "realme_diag": _realme_diag_text(snap, thr),
        }
        return cached

    monsters = _tracked_monsters(snap, state)
    truth = _outer_class_dets(snap, REALME, thr)
    truth = _realme_prior_filter(state, snap, truth, mm)
    _update_facing_arbiter(state, truth, seq)
    source, box, reason, used_truth = _realme_resolve(
        state, snap, truth, thr, mm, at_center)
    realmes = list(truth) if used_truth else []
    if box is not None and not used_truth:
        cx = (box[0] + box[2]) / 2.0
        cy = (box[1] + box[3]) / 2.0
        realmes = [SimpleNamespace(
            name=REALME, conf=0.0, zone="outer", screen_valid=True,
            screen_xyxy=box, screen_center=(cx, cy))]

    chosen, why = None, ""
    chosen_rank = None
    chosen_box_kind = None
    hit_count = 0                      # 攻击范围内命中的 monster 数量（群体攻击判据）
    from fullmap_tracking import directional_attack_box, skirmish_box
    facing = _known_facing(state)
    behind_x = float(CONFIG.get("attack_behind_x", 40.0))
    # 群攻开启时：横向对称范围替代 forward
    attack_lateral = GROUP_ATTACK_RANGE if GROUP_ATTACK_ENABLED else None
    for monster in monsters:
        try:
            mbox = tuple(float(v) for v in monster.screen_xyxy)
        except (TypeError, ValueError):
            continue                   # 没有可用屏幕框的怪物不参与判定
        if _attack_blacklist_hit(state, mbox):
            continue                   # 退避黑名单内的位置本帧不选中
        if monster_filter is not None and not monster_filter(monster):
            continue                   # P8：栏外怪只被战斗层忽略，不影响拓扑巡路
        for realme in realmes:
            front = directional_attack_box(
                realme.screen_xyxy, facing, ATTACK_RANGE, behind_x,
                lateral=attack_lateral)
            rear = (directional_attack_box(
                realme.screen_xyxy, facing, ATTACK_RANGE, behind_x,
                rear=True, lateral=attack_lateral)
                    if CONFIG.get("attack_rear_box_enabled", True) else None)
            # 面积门槛：怪框与攻击盒的相交面积须 ≥ 怪框面积的 attack_hit_min_overlap
            # 才算命中（0=旧行为：边界擦碰即命中）。默认 0.10 只滤掉“贴边擦一下”
            # 的极端情况，减少空挥。
            _min_ov = max(0.0, min(1.0, float(
                CONFIG.get("attack_hit_min_overlap", 0.0) or 0.0)))
            _front_hit = (_box_intersects(mbox, front)
                          and _box_overlap_ratio(front, mbox) >= _min_ov)
            _rear_hit = (rear is not None and _box_intersects(mbox, rear)
                         and _box_overlap_ratio(rear, mbox) >= _min_ov)
            box_kind = "front" if _front_hit else (
                "rear" if _rear_hit else None)
            if box_kind is None:
                continue
            hit_count += 1             # 每只怪物只计一次
            rx0 = (realme.screen_xyxy[0] + realme.screen_xyxy[2]) / 2.0
            ry0 = (realme.screen_xyxy[1] + realme.screen_xyxy[3]) / 2.0
            mx0, my0 = _box_center(mbox)
            d = _dist((mx0, my0), (rx0, ry0))
            side = "left" if mx0 < rx0 else "right"
            facing_rank = 1 if facing in ("left", "right") and side != facing else 0
            rank = (facing_rank, 0 if box_kind == "front" else 1, d,
                    int(getattr(monster, "track_id", 0) or 0))
            if chosen_rank is None or rank < chosen_rank:
                chosen_rank = rank
                chosen_box_kind = box_kind
                chosen = (monster, realme)
                state["attack_box"] = front if box_kind == "front" else rear
            break
    state["attack_hit_count"] = hit_count
    state["attack_box_kind"] = chosen_box_kind
    state["attack_probe_track_id"] = (getattr(chosen[0], "track_id", None)
                                      if chosen is not None else None)
    if chosen is not None and CONFIG.get("attack_skirmish_enabled", False):
        state["attack_skirmish_box"] = skirmish_box(
            chosen[1].screen_xyxy, CONFIG.get("attack_skirmish_distance_px", 60.0))
    else:
        state["attack_skirmish_box"] = None

    # 真值 realme 才更新记忆/锚点；兜底位置、短暂丢帧沿用值都不能续期
    if used_truth and truth:
        best = chosen[1] if chosen is not None else max(
            realmes, key=lambda d: float(getattr(d, "conf", 0.0)))
        _remember_realme(state, best, mm, at_center)

    if chosen is not None:
        monster, realme = chosen
        rx = (realme.screen_xyxy[0] + realme.screen_xyxy[2]) / 2.0
        ry = (realme.screen_xyxy[1] + realme.screen_xyxy[3]) / 2.0
        dist = _dist(monster.screen_center, (rx, ry))
        conf_txt = (f"{monster.conf:.2f}" if source == "真值"
                    else f"兜底 {source}")
        why = (f"{REALME} {chosen_box_kind} 攻击盒与 {MONSTER} 框相交（track="
               f"{getattr(monster, 'track_id', None)}，{MONSTER} conf "
               f"{conf_txt}，距 {REALME} 中心 {dist:.0f}px，来源={source}）")
    elif not realmes:
        why = f"本帧没有 {REALME} 框，且兜底不可用（{reason}）"
    elif not monsters:
        why = (f"{REALME} 攻击范围内没有 {MONSTER}（本帧没有 {MONSTER} 框，"
               f"来源={source}）")
    else:
        why = (f"{len(monsters)} 个 {MONSTER} 的框都不与 {REALME} 攻击范围相交"
               f"（来源={source}）")

    try:
        _log_attack_frame(state, monsters, realmes, chosen, seq, source)
    except Exception:
        pass          # 诊断日志失败绝不能影响攻击判定（2026-12-20：rng['left'] KeyError 教训）
    result = (chosen is not None, why,
              tuple(chosen[0].screen_xyxy) if chosen else None,
              tuple(chosen[1].screen_xyxy) if chosen else None, [])
    state["probe_seq"] = seq
    state["probe_at"] = time.monotonic()
    state["probe_key"] = key
    state["probe_source"] = source
    state["probe"] = result
    state["probe_diag"] = {
        "seq": seq, "source": source, "has": result[0], "why": result[1],
        "mbox": result[2], "rbox": result[3],
        "realme_diag": _realme_diag_text(snap, thr),
    }
    return result


def _log_attack_frame(state, monsters, realmes, chosen, seq, source="真值"):
    """攻击判定诊断日志（限频 1 秒）：框数、最高 conf、命中数、结论。"""
    now = time.monotonic()
    if now - float(state.get("attack_log_ts", 0.0)) < 1.0:
        return
    state["attack_log_ts"] = now
    top_m = max((d.conf for d in monsters), default=None)
    top_r = max((d.conf for d in realmes), default=None)
    rng = ATTACK_RANGE
    if top_m is None and top_r is None:
        verdict = f"本帧没有 {REALME}/{MONSTER} 框"
    elif top_r is None:
        verdict = f"没有 {REALME} 框（攻击范围无法确定）"
    elif top_m is None:
        verdict = f"没有 {MONSTER} 框"
    elif chosen is not None:
        r_conf = (f"conf {chosen[1].conf:.2f}" if source == "真值"
                  else f"兜底 {source}")
        verdict = (f"命中（{MONSTER} conf {chosen[0].conf:.2f} / "
                   f"{REALME} {r_conf}）")
    else:
        verdict = f"{MONSTER} 框都不与外扩范围相交"
    r_top_txt = ("无" if top_r is None else
                 (f"{top_r:.2f}" if source == "真值" else f"兜底{source}"))
    hit_n = int(state.get("attack_hit_count", 0) or 0)
    atk_key = _attack_key_for_state(state)
    # 2026-12-20：attack_range_px 只有 up/down/forward（没有 left/right），原来直接
    # rng['left'] 每次打日志都抛 KeyError，把 _attack_probe 整帧作废；改成按实际键拼接。
    _rng_names = (("up", "上"), ("down", "下"), ("forward", "前"),
                  ("left", "左"), ("right", "右"))
    _rng_txt = "/".join(f"{cn}{rng[k]}" for k, cn in _rng_names if k in rng) or str(rng)
    _diag(f"[attack] seq={seq} 来源={source}：{REALME} 框 {len(realmes)} 个（最高 conf "
        f"{r_top_txt}），{MONSTER} 框 {len(monsters)} 个"
        f"（最高 conf {'无' if top_m is None else f'{top_m:.2f}'}），外扩 "
        f"{_rng_txt}px，"
        f"范围内 {hit_n} 只 → "
        f"结论：{verdict}，{'允许' if chosen else '不按'} {atk_key.upper()}")


def _jump_px(prev, me, anchor):
    """相对上一入窗帧的最大位移（x 方向看双方，y 方向看锚点）。"""
    t_cy = (prev["t_box"][1] + prev["t_box"][3]) / 2.0
    return max(
        abs(me.screen_center[0] - prev["me_x"]),
        abs(anchor.screen_center[0] - prev["t_x"]),
        abs(anchor.screen_center[1] - t_cy),
    )


def _is_suspect(state, snap, me, anchor):
    """本帧是否「跳变可疑」：相对上一帧位移超过 jump_limit_px。

    可疑帧不参与平滑、不触发垂直停机、不改攻击键状态——单帧误判不能推动任何动作。
    结果按 seq 缓存：主循环 12.5Hz 轮询同一帧时不会重复判定/重复计数。
    """
    seq = getattr(snap, "seq", None)
    if state.get("suspect_seq") == seq:
        return bool(state.get("suspect_result"))
    hist = state.get("hist") or []
    result = False
    if hist and me is not None and anchor is not None and hist[-1].get("seq") != seq:
        result = _jump_px(hist[-1], me, anchor) > CONFIG["jump_limit_px"]
    state["suspect_seq"] = seq
    state["suspect_result"] = result
    return result


def _record(state, snap, me, anchor):
    """把一帧的检测结果压入平滑窗口；同一 seq 只入窗一次。

    返回 True 表示本帧是新数据且已入窗，False 表示重复帧 / 跳变帧被丢弃。
    """
    if snap is None or me is None or anchor is None:
        return False
    hist = state.setdefault("hist", [])
    seq = getattr(snap, "seq", None)
    if hist and hist[-1]["seq"] == seq:
        return False
    if _is_suspect(state, snap, me, anchor):
        return False
    has, _why, mbox, rbox, _fails = _attack_probe(snap, state)
    hist.append({
        "seq": seq,
        "gen": state.get("gen", 0),
        "me_x": me.screen_center[0],
        "t_x": anchor.screen_center[0],
        "t_box": tuple(anchor.screen_xyxy),
        "attack": has,
        "monster_box": mbox,
        "realme_box": rbox,
    })
    window = max(1, int(CONFIG["smooth_frames"]))
    if len(hist) > window:
        del hist[:-window]
    return True


def _effective(state):
    """按平滑窗口给出 (水平误差, 是否可攻击, 说明, T 框, monster 框)。

    窗口内过半帧命中才算「可攻击」，monster / realme 框取这些帧的中位数再复核一次
    几何条件（防止平滑后位置漂出范围）；帧数不足时按已有帧算。
    """
    hist = state.get("hist") or []
    if not hist:
        return (None, False, "没有可用帧", None, None)
    # 误差只用"本次按键之后"的帧：按住方向键移动时用旧帧取中位数会产生滞后，
    # 导致过冲；攻击判定仍用完整窗口（它是位置无关的存在性判定）。
    gen = state.get("gen", 0)
    fresh = [h for h in hist if h.get("gen") == gen] or hist
    err = _median([h["t_x"] for h in fresh]) - _median([h["me_x"] for h in fresh])
    tbox = tuple(_median([h["t_box"][i] for h in hist]) for i in range(4))

    flags = [h["attack"] for h in hist]
    if sum(1 for flag in flags if flag) * 2 < len(flags):
        _has, why, _mbox, _rbox, _fails = state.get("probe") or (
            False, f"{REALME} 攻击范围内没有 {MONSTER}", None, None, [])
        return (err, False,
                f"{why}（平滑窗口 {len(flags)} 帧里多数没有命中）",
                tbox, None)

    boxes = [h["monster_box"] for h in hist if h["monster_box"]]
    rboxes = [h["realme_box"] for h in hist if h["realme_box"]]
    if not boxes or not rboxes:
        return err, False, f"{REALME} 攻击范围内没有 {MONSTER}", tbox, None
    mbox = tuple(_median([b[i] for b in boxes]) for i in range(4))
    rbox = tuple(_median([b[i] for b in rboxes]) for i in range(4))
    zone = _expand_box(rbox, ATTACK_RANGE)
    cx = (mbox[0] + mbox[2]) / 2.0
    cy = (mbox[1] + mbox[3]) / 2.0
    if not (zone[0] <= cx <= zone[2] and zone[1] <= cy <= zone[3]):
        return (err, False,
                f"{REALME} 攻击范围内没有 {MONSTER}"
                f"（平滑后中心 ({cx:.0f},{cy:.0f}) 不在外扩范围内）",
                tbox, mbox)
    rx = (rbox[0] + rbox[2]) / 2.0
    ry = (rbox[1] + rbox[3]) / 2.0
    return (err, True,
            f"{REALME} 攻击范围内有 {MONSTER}"
            f"（距 {REALME} 中心 {_dist((cx, cy), (rx, ry)):.0f}px）",
            tbox, mbox)


def _log_attack(state, has, why, tbox, mbox, seq):
    """只在「可攻击 / 不可攻击」状态切换时各打一条日志。"""
    if has:
        if state.get("attack_ok") is not True:
            state["attack_ok"] = True
            log(f"{REALME} 攻击范围内有 {MONSTER}，允许 "
                f"{_attack_key_for_state(state).upper()}：{why}，"
                f"{MONSTER} 框={_fmt_xyxy(mbox)}，目标框={_fmt_xyxy(tbox)}，"
                f"帧 seq={seq}")
    elif state.get("attack_ok") is not False:
        state["attack_ok"] = False
        log(f"{REALME} 攻击范围内无 {MONSTER}，不按 {ATTACK_KEY.upper()}：{why}；"
            f"目标框={_fmt_xyxy(tbox)}，帧 seq={seq}")


def _rand_ms(pair, sigma=0.40) -> float:
    """从配置的 (lo, hi) 毫秒区间取随机时长，返回秒；区间写反也能用。

    拟人化开启时按右偏对数正态采样：以区间中值作为均值反推中位数，
    均值保持不变（平均节奏/DPS 不变），分布右偏（多数快、偶尔慢）。
    关闭 human_lognorm_enabled 时退回原来的均匀分布。
    """
    lo, hi = float(pair[0]), float(pair[1])
    if hi < lo:
        lo, hi = hi, lo
    if hi <= lo:
        return lo / 1000.0
    if not (CONFIG.get("human_enabled", True)
            and CONFIG.get("human_lognorm_enabled", True)):
        return random.uniform(lo, hi) / 1000.0
    med = _lognorm_median_for_mean((lo + hi) / 2.0, sigma)
    return _rand_lognorm_ms(med, sigma, lo, hi) / 1000.0


def _rand_s(spec, default=0.0) -> float:
    """秒制时长取值：数值原样返回；(lo, hi) 秒区间随机（复用 _rand_ms 的拟人化分布）。"""
    if spec is None:
        spec = default
    if isinstance(spec, (list, tuple)) and len(spec) >= 2:
        try:
            lo, hi = float(spec[0]), float(spec[1])
        except (TypeError, ValueError):
            return float(default)
        if hi < lo:
            lo, hi = hi, lo
        if hi <= lo:
            return lo
        return _rand_ms((lo * 1000.0, hi * 1000.0))
    try:
        return float(spec)
    except (TypeError, ValueError):
        return float(default)


def _jit_s(state, key, spec, default=0.0, seed=None) -> float:
    """同一 seed（默认当前阶段起点）内只采样一次的秒制时长。

    用于“每帧拿阈值去比较已流逝时间”的判定：如果每帧重新随机，
    实际触发时间会偏向区间最小值，所以按窗口缓存一次采样结果。
    """
    if not isinstance(spec, (list, tuple)) or len(spec) < 2:
        try:
            return float(spec)
        except (TypeError, ValueError):
            return float(default)
    token = seed if seed is not None else float(state.get("dl_phase_enter_at") or 0.0)
    sk = "jit_" + str(key)
    if state.get(sk + "_token") != token:
        state[sk + "_token"] = token
        state[sk] = _rand_s(spec, default)
    try:
        return float(state.get(sk))
    except (TypeError, ValueError):
        return float(default)


def _lognorm_median_for_mean(mean_ms: float, sigma: float) -> float:
    """均匀分布均值 → 对数正态中位数（换成右偏分布但保持均值不变）。

    供 _rand_ms 之类的时长采样把「均匀分布的均值」换算成对数正态中位数，
    避免「换了分布、平均 DPS 也跟着变」。
    """
    s = max(0.01, float(sigma))
    return float(mean_ms) / math.exp(s * s / 2.0)


def _rand_lognorm_ms(median_ms, sigma, lo_ms=None, hi_ms=None) -> float:
    """右偏对数正态采样（毫秒）：median 是 50 分位，sigma 控制右尾长度。

    人类操作时长右偏（大量快动作 + 少量慢动作），均匀分布偏度≈0，容易被统计识别。
    默认按 ±2.33σ 做分位数软截断（约 P1~P99）：越界重抽 8 次，仍越界才夹紧，
    避免硬截断在上下界堆积成尖峰。
    """
    med = max(1.0, float(median_ms))
    s = max(0.01, float(sigma))
    lo = med * math.exp(-2.33 * s) if lo_ms is None else float(lo_ms)
    hi = med * math.exp(2.33 * s) if hi_ms is None else float(hi_ms)
    if hi < lo:
        lo, hi = hi, lo
    lo = max(1.0, lo)
    hi = max(lo, hi)
    value = med
    for _ in range(8):
        value = med * random.lognormvariate(0.0, s)
        if lo <= value <= hi:
            return value
    return min(hi, max(lo, value))


def _rand_lognorm_s(median_s, sigma, lo_s=None, hi_s=None) -> float:
    """右偏对数正态采样（秒）：参数含义同 _rand_lognorm_ms。"""
    lo_ms = None if lo_s is None else max(1.0, float(lo_s) * 1000.0)
    hi_ms = None if hi_s is None else max(1.0, float(hi_s) * 1000.0)
    return _rand_lognorm_ms(float(median_s) * 1000.0, sigma, lo_ms, hi_ms) / 1000.0


# ------------------ 拟人化日志（分类：拟人化 / logs/modules/human.log） ------------------ #
# 宿主的 _log_module_of 按行内 [拟人化] 标签归到「拟人化」分类。事件明细仍走
# _diag（log_verbose 开时才打）；这里始终输出：启动配置摘要一次 + 每 30s 统计一行。
_HST = {"t0": None, "cfg_logged": False, "cnt": {}, "ms": {}}


def _human_stat(kind, ms=0.0):
    """拟人化埋点：累加某类动作的次数与耗时（毫秒），由 _human_stats_tick 汇总。"""
    try:
        _HST["cnt"][kind] = _HST["cnt"].get(kind, 0) + 1
        _HST["ms"][kind] = _HST["ms"].get(kind, 0.0) + float(ms or 0.0)
    except Exception:
        pass


def _human_cfg_text(key, default):
    v = CONFIG.get(key, default)
    try:
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            return "%g~%g" % (float(v[0]), float(v[1]))
        return "%g" % float(v)
    except Exception:
        return str(v)


def _human_summary_text() -> str:
    """拟人化启动摘要（只打一次）：开关/分布 + 各动作时长区间，方便对照日志。"""
    return ("[拟人化] 配置：开关=%s 对数正态=%s 最小按键=%sms 点按=%sms "
            "转身惯性=%sms 枢轴=%sms 过冲反按=%sms×%d%% 松Z延迟=%sms "
            "迟疑=12%%(40~100ms) 静止微调=%s(%sms) 落点抖动=±%spx 攻击鼠标=%s"
            % ("开" if CONFIG.get("human_enabled", True) else "关",
               "开" if CONFIG.get("human_lognorm_enabled", True) else "关",
               _human_cfg_text("human_min_press_ms", 60),
               _human_cfg_text("human_tap_hold_ms", (80, 150)),
               _human_cfg_text("human_turn_follow_ms", (60, 80)),
               _human_cfg_text("human_turn_windup_ms", (30, 50)),
               _human_cfg_text("human_turn_overshoot_tap_ms", 45),
               int(float(CONFIG.get("human_turn_overshoot_prob", 0.3)) * 100),
               _human_cfg_text("human_attack_release_ms", (80, 220)),
               "开" if CONFIG.get("human_idle_micro") else "关",
               _human_cfg_text("human_idle_hold_ms", (60, 80)),
               _human_cfg_text("human_move_target_jitter_px", (0.8, 2.0)),
               "开" if CONFIG.get("attack_mouse_enabled", True) else "关"))


def _human_stats_tick(now=None) -> None:
    """首次调用打启动摘要，之后每 30s 打一行「拟人化 30s 统计」。"""
    now = time.monotonic() if now is None else float(now)
    if _HST["t0"] is None:
        _HST["t0"] = now
        if not _HST["cfg_logged"]:
            _HST["cfg_logged"] = True
            log(_human_summary_text())
        return
    if now - float(_HST["t0"]) < 30.0:
        return
    _HST["t0"] = now
    cn, ms = _HST["cnt"], _HST["ms"]
    if not cn:
        return
    labels = (("tap", "点按"), ("turn", "转身"), ("hes", "迟疑"),
              ("zrel", "延迟松手"), ("idle", "静止微调"), ("jit", "落点抖动"))
    parts = []
    for k, name in labels:
        n = cn.get(k, 0)
        if n:
            parts.append("%s×%d(均%.0fms)" % (name, n, ms.get(k, 0.0) / n))
    _diag("[拟人化] 30s：" + (" ".join(parts) if parts else "无动作"))
    _HST["cnt"] = {}
    _HST["ms"] = {}


# ------------------ 键盘节奏层（默认关闭；不叠加采样链路，只做调制/选型） ------------------ #
# 1/f 节奏慢漂移：全局节奏因子缓慢起伏（OU 过程），乘在已采样时长上；
# burst-pause：连续多次快速操作后，在自然停顿点插入一次长停顿；
# 两者都只调制 _human_hold_s 与迟疑点，时长采样仍是单次右偏对数正态。
_RHY = {"t0": None, "factor": 1.0, "burst_n": 0, "burst_need": 0,
        "pause_until": 0.0}


def _human_rhythm_tick(now=None) -> float:
    """1/f 节奏慢漂移：返回当前节奏因子（乘在时长均值上，1.0=不变）。"""
    if not CONFIG.get("human_rhythm_enabled", False):
        return 1.0
    now = time.monotonic() if now is None else float(now)
    if _RHY["t0"] is None:
        _RHY["t0"] = now
        _RHY["factor"] = 1.0
        return 1.0
    try:
        tau = max(5.0, float(CONFIG.get("human_rhythm_tau_s", 30.0)))
        lo, hi = (float(CONFIG.get("human_rhythm_range", (0.80, 1.25))[0]),
                  float(CONFIG.get("human_rhythm_range", (0.80, 1.25))[1]))
        if hi < lo:
            lo, hi = hi, lo
    except (TypeError, ValueError, IndexError):
        return 1.0
    dt = max(0.01, now - float(_RHY["t0"]))
    _RHY["t0"] = now
    half = 0.5 * (hi - lo)
    f = float(_RHY["factor"])
    # OU：向 1.0 均值回归 + 与时间常数匹配的噪声，再夹回 [lo, hi]
    f += -(f - 1.0) * dt / tau
    f += half * 0.35 * random.gauss(0.0, 1.0) * math.sqrt(dt / tau)
    _RHY["factor"] = min(max(f, lo), hi)
    return float(_RHY["factor"])


def _human_burst_pause(now=None) -> float:
    """爆发-停顿：处于长停顿期返回剩余秒数；否则累计操作数，到阈值按概率
    触发一次长停顿（0.5~3s 右偏）。只应在自然停顿点（迟疑/换目标/到站）调用。"""
    if not CONFIG.get("human_burst_enabled", False):
        return 0.0
    now = time.monotonic() if now is None else float(now)
    pause_until = float(_RHY.get("pause_until") or 0.0)
    if now < pause_until:
        return pause_until - now
    if float(_RHY.get("burst_need") or 0.0) <= 0.0:
        try:
            _RHY["burst_need"] = max(1, int(_rand_ms(
                CONFIG.get("human_burst_n", (3, 8)))))
        except Exception:
            _RHY["burst_need"] = 5
    _RHY["burst_n"] = int(_RHY.get("burst_n") or 0) + 1
    if int(_RHY["burst_n"]) < int(_RHY["burst_need"]):
        return 0.0
    _RHY["burst_n"] = 0
    _RHY["burst_need"] = 0
    if random.random() >= float(CONFIG.get("human_burst_prob", 0.65)):
        return 0.0
    try:
        pause = _rand_s(CONFIG.get("human_burst_pause_s", (0.5, 3.0)))
    except Exception:
        pause = 1.0
    _RHY["pause_until"] = now + max(0.0, pause)
    return max(0.0, pause)


def _rand_exgauss_ms(spec, tau_frac=0.45, sigma_frac=0.18) -> float:
    """反应时 ex-Gaussian：高斯主体 + 指数长尾（偶尔走神），均值保持区间中点。

    tau = mean·tau_frac 给指数尾，mu = mean − tau（tau_frac<1 保证 mu>0）；
    截断到 spec 的 [lo, hi]（8 次重试后夹取）。
    """
    try:
        lo, hi = float(spec[0]), float(spec[1])
    except (TypeError, ValueError, IndexError):
        return float(_rand_ms(spec))
    if hi < lo:
        lo, hi = hi, lo
    mean = 0.5 * (lo + hi)
    tau = mean * float(tau_frac)
    mu = max(1e-4, mean - tau)
    sigma = mean * float(sigma_frac)
    for _ in range(8):
        v = random.gauss(mu, sigma) + random.expovariate(1.0 / tau)
        if lo - 1e-9 <= v <= hi + 1e-9:
            return v
    v = random.gauss(mu, sigma) + random.expovariate(1.0 / tau)
    return min(max(v, lo), hi)


def _human_reaction_s(spec) -> float:
    """反应时采样：默认右偏对数正态；human_exgauss_enabled 时走 ex-Gaussian。"""
    if CONFIG.get("human_exgauss_enabled", False):
        try:
            return _rand_exgauss_ms(spec)
        except Exception:
            pass
    return _rand_ms(spec)


def _human_switch_s(spec, n_targets=0) -> float:
    """换目标犹豫：Hick 律（决策时长随候选目标数对数增长）+ ex-Gaussian 兜底。"""
    if (CONFIG.get("human_hick_enabled", False) and n_targets
            and int(n_targets) > 0):
        try:
            a = float(CONFIG.get("human_hick_a_s", 0.12))
            b = float(CONFIG.get("human_hick_b_s", 0.06))
            delay = a + b * math.log2(float(n_targets) + 1.0)
            lo, hi = float(spec[0]), float(spec[1])
            return min(max(delay, min(lo, hi)), max(lo, hi))
        except (TypeError, ValueError, IndexError):
            pass
    return _human_reaction_s(spec)


def _human_release_jitter_s() -> float:
    """松键时点固有抖动（手指离开的随意性）；human_release_jitter_ms=0 关闭。"""
    if not CONFIG.get("human_enabled", True):
        return 0.0
    spec = CONFIG.get("human_release_jitter_ms", 0)
    if not spec:
        return 0.0
    try:
        if isinstance(spec, (list, tuple)):
            return _rand_ms(spec)
        return max(0.0, float(spec))
    except (TypeError, ValueError):
        return 0.0


def _human_hold_s(seconds, sigma=0.35, min_s=0.0, max_s=None) -> float:
    """把任意键鼠按住/间隔时长统一成人味时长，保持原均值的右偏分布。

    标量配置也走这里，避免「配置了固定 30/45ms 就绕开对数正态」；有物理安全
    上限的调用方传 max_s，随机化后仍会夹回安全范围。
    """
    base = max(0.0, float(seconds))
    # 1/f 节奏慢漂移（默认关）：只调制均值，采样仍是单次右偏对数正态
    if CONFIG.get("human_rhythm_enabled", False):
        base *= _human_rhythm_tick()
    floor = max(0.0, float(min_s))
    ceiling = None if max_s is None else max(floor, float(max_s))
    if base <= 0.0:
        return floor
    if not CONFIG.get("human_enabled", True):
        value = base
    elif CONFIG.get("human_lognorm_enabled", True):
        sigma = max(0.01, float(sigma))
        median = max(0.001, base) / math.exp(sigma * sigma / 2.0)
        value = _rand_lognorm_s(median, sigma)
    else:
        value = base * random.uniform(0.85, 1.15)
    value = max(floor, value)
    return value if ceiling is None else min(ceiling, value)


def _interruptible_sleep(seconds: float) -> None:
    """S2: 可中断睡眠——优先走 api.sleep（10ms 粒度），停止标志置位后立刻返回。"""
    _api = globals().get("api")
    if _api is not None and hasattr(_api, "sleep"):
        _api.sleep(seconds)
        return
    time.sleep(max(0.0, float(seconds)))


def _poll_sleep():
    """主循环节拍：围绕 poll_interval 右偏抖动，打散固定网格（可被停止信号打断）。"""
    base = max(0.02, float(CONFIG.get("poll_interval", 0.08)))
    _interruptible_sleep(_rand_lognorm_ms(base * 1000.0, 0.10,
                                          base * 700.0, base * 1400.0) / 1000.0)


def _attack_tap_gap_s() -> float:
    """攻击换向的最小间隔：中位 0.42s 右偏；关闭时退回旧固定 0.3s。"""
    if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
        return 0.3
    return _rand_lognorm_s(0.42, 0.35, 0.22, 1.0)


def _attack_vertical_jump_gap_s() -> float:
    """纵向补跳间隔：中位 0.85s 右偏；关闭时退回 attack_vertical_jump_s 固定值。"""
    if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
        return float(CONFIG.get("attack_vertical_jump_s", 0.8))
    return _rand_lognorm_s(0.85, 0.45, 0.30, 2.6)


def _safety_sync_gap_s() -> float:
    """安全区回拉重同步间隔：中位 0.70s 右偏；关闭时退回旧固定 0.8s。"""
    if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
        return 0.8
    return _rand_lognorm_s(0.70, 0.30, 0.40, 1.3)


def _rest_detour_s() -> float:
    """休息点卡住反向找下落点的时长：中位 0.50s 右偏；关闭时退回旧固定 0.45s。"""
    if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
        return 0.45
    return _rand_lognorm_s(0.50, 0.35, 0.25, 1.0)


def _tap_hold_ms() -> float:
    """拟人化点按：每次按下重新取随机时长，绝不固定成一个数。

    拟人化开启时用 human_tap_hold_ms（默认 80~150ms，衔接更顺）；
    关闭拟人化时退回旧的固定 100~200ms，行为与旧版一致。
    """
    pair = (CONFIG.get("human_tap_hold_ms") if CONFIG.get("human_enabled")
            else (100.0, 200.0))
    try:
        lo, hi = float(pair[0]), float(pair[1])
    except (TypeError, ValueError, IndexError):
        lo, hi = 100.0, 200.0
    if hi < lo:
        lo, hi = hi, lo
    lo, hi = max(1.0, lo), max(1.0, hi)
    if (CONFIG.get("human_enabled")
            and CONFIG.get("human_lognorm_enabled", True) and hi > lo):
        med = _lognorm_median_for_mean((lo + hi) / 2.0, 0.35)
        return _rand_lognorm_ms(med, 0.35, lo, hi)
    return random.uniform(lo, hi)


def _tap_key(key: str, label: str = "", hold_ms: float | None = None) -> float:
    """单次点按：down → 随机按住 → up；写日志带上本次按住毫秒数。

    hold_ms=None 时沿用 100~200ms；补跳等场景可传配置里的固定随机区间。
    """
    min_s = (float(CONFIG.get("human_min_press_ms", 60)) / 1000.0
             if CONFIG.get("human_enabled", True) else 0.0)
    if hold_ms is None:
        ms = max(_tap_hold_ms(), min_s * 1000.0)
    elif isinstance(hold_ms, (list, tuple)):
        # 区间在本次调用内一次采样；调用方若传已采样值会叠加两层右偏（方差相乘）
        ms = max(_rand_ms(hold_ms), min_s * 1000.0)
    else:
        ms = _human_hold_s(float(hold_ms) / 1000.0, min_s=min_s) * 1000.0
    try:
        kb.down(key)
        sleep(ms / 1000.0)
    finally:
        try:
            kb.up(key)
        except Exception as exc:
            log(f"松开 {key.upper()} 失败（停止时会兜底释放）：{exc}")
    _diag(f"[拟人化] {label or key.upper()} 按住 {ms:.0f}ms（随机）")
    _human_stat("tap", ms)
    return ms


def _human_move_dx(state, dx, now):
    """拟人化落点抖动：每 0.8~1.5s 重抽一次 ±(0.8~2)px 偏移。

    只改“往哪走/何时停”的目标，不改变闭环本身；抖动幅度远小于死区，
    不会造成左右来回点。
    """
    if not CONFIG["human_enabled"]:
        return dx
    until = float(state.get("human_move_jit_until") or 0.0)
    if now >= until:
        amp = _rand_uniform(CONFIG.get("human_move_target_jitter_px", (0.8, 2.0)))
        state["human_move_jit_x"] = random.uniform(-amp, amp)
        state["human_move_jit_until"] = now + _rand_s((0.8, 1.5))
        _human_stat("jit", 0.0)
    return dx + float(state.get("human_move_jit_x") or 0.0)


def _idle_micro(state, err=None):
    """静止时极低频的微调：25~60s 一次，按住 60~80ms，**朝目标方向**轻推。

    只在没有按住方向键、jc 未抑制时触发。方向按误差符号取，按住时长再夹到
    「不超过剩余误差的 90%」，所以推完只会更接近中心，不会把自己推出死区；
    折算位移约 1.2~1.6px，远小于 jump_limit_px(24px)，不参与误差计算，
    不会被判成跳变帧。上一版 2.5~7s 一次、12~35ms，实机有瞬移感，已放缓。
    """
    if not CONFIG["human_enabled"] or not CONFIG["human_idle_micro"]:
        return
    if state.get("dir_held") or state.get("jc_suppress"):
        return
    if err is None or abs(err) < 0.8:
        return          # 剩余误差太小 → 任何动作都会 <60ms，按规则直接放弃
    now = time.monotonic()
    if now < state.get("next_idle_micro", 0.0):
        return
    key = "right" if err > 0 else "left"
    if CONFIG.get("human_enabled", True):
        _human_turn_transition(state, key, old_key="")
    spd = _clamp(float(state.get("speed_est") or CONFIG["speed_px_per_sec"]), 5.0, 120.0)
    ms = _rand_ms(CONFIG["human_idle_hold_ms"]) * 1000.0
    ms = min(ms, abs(err) * 0.9 / spd * 1000.0)      # 不超过剩余误差的 90%
    ms = max(ms, CONFIG["human_min_press_ms"])       # 但绝不发 <60ms 的按键
    _iv_lo, _iv_hi = CONFIG["human_idle_interval_s"]
    state["next_idle_micro"] = now + _rand_ms(
        (float(_iv_lo) * 1000.0, float(_iv_hi) * 1000.0), 0.45)
    state["dir_held"] = key
    try:
        kb.down(key)
        sleep(ms / 1000.0)
    except Exception as exc:
        log(f"静止微调按 {key} 失败（忽略）：{exc}")
    finally:
        try:
            kb.up(key)
        except Exception as exc:
            log(f"静止微调松开 {key} 失败（停止时会兜底释放）：{exc}")
        state["dir_held"] = None
    _diag(f"[拟人化] 静止微调：朝目标点一下 {key} {ms:.0f}ms（误差 {err:+.1f}px）")
    _human_stat("idle", ms)




def _schedule_z_release(state, reason):
    """拟人化松手：目标消失/出范围时晚 80~220ms 再松，期间重新锁定则取消。"""
    if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
        _z_release(state, reason)
        return
    if not state.get("z_held"):
        _z_release(state, reason)
        return
    if state.get("z_release_due"):
        return                            # 已经在排队，别每帧把到期时间往后推
    delay = _rand_ms(CONFIG.get("human_attack_release_ms", (80, 220)))
    state["z_release_due"] = time.monotonic() + delay
    state["z_release_reason"] = reason
    _diag(f"[拟人化] 延迟松手 {delay*1000:.0f}ms（{reason}）")
    _human_stat("zrel", delay * 1000.0)


def _tick_z_release(state):
    """执行到期的拟人化松手；主循环每轮调用一次。"""
    due = state.get("z_release_due")
    if not due:
        return
    if time.monotonic() < float(due):
        return
    state["z_release_due"] = None
    reason = state.pop("z_release_reason", "")
    _z_release(state, reason)


def _tap_hesitation(label="") -> float:
    """点按方向键后偶尔慢半拍再出手；返回额外等待秒数。

    键盘节奏层（默认关）开启时，优先由 burst-pause 决定：爆发期结束会在
    这里插入一次 0.5~3s 的长停顿（人类连打一阵后会停下看一眼）。
    """
    if not CONFIG["human_enabled"]:
        return 0.0
    burst = _human_burst_pause()
    if burst > 0.0:
        _diag(f"[拟人化] 爆发后长停顿 {burst*1000:.0f}ms"
              + (f"（{label}）" if label else ""))
        _human_stat("hes", burst * 1000.0)
        sleep(burst)
        return burst
    if random.random() >= 0.12:
        return 0.0
    delay = _rand_ms((40, 100))
    _diag(f"[拟人化] 点按后迟疑 {delay*1000:.0f}ms"
          + (f"（{label}）" if label else ""))
    _human_stat("hes", delay * 1000.0)
    sleep(delay)
    return delay


def _z_release(state, reason="", immediate=False):
    """松开当前按住的攻击键，并释放当前锁定的 monster（目标消失/切换/攻击结束）。"""
    state.pop("z_release_due", None)
    state.pop("z_release_reason", None)
    lock = state.pop("attack_lock", None)
    if lock is not None:
        state["atk_key"] = None
        _diag(f"[攻击] 释放锁定 {MONSTER}（{reason or '攻击结束'}）："
            f"方向={str(lock.get('key') or '-').upper()}，"
            f"框={_fmt_xyxy(lock.get('box'))}")
    if not state.get("z_held"):
        state["atk_key_held"] = None
        return
    key = str(state.get("atk_key_held") or ATTACK_KEY).strip().lower() or ATTACK_KEY
    if not immediate:
        _rj = _human_release_jitter_s()
        if _rj > 0.0:
            sleep(_rj)
    try:
        kb.up(key)
        _diag(f"已松开 {key.upper()}（{reason}）" if reason else f"已松开 {key.upper()}")
    except Exception as exc:
        # 主程序停止脚本时会统一 release_all，这里失败不会导致键位永久卡住
        log(f"松开 {key.upper()} 失败（停止时会兜底释放）：{exc}")
    finally:
        state["z_held"] = False
        state["atk_key_held"] = None
        # 松开后要重新攒确认帧才能再按，防止“抬了立刻又按”在阈值边缘抖动
        state["ready_n"] = 0
        state["ready_seq"] = None


def _human_turn_transition(state, new_key, old_key=None, release=None,
                           tap_key=None, pivot_pair=None):
    """水平换向的统一拟人化过渡：惯性跟随 → 收脚 → 枢轴 → 可选过冲反按。

    平台挂机 / 平台巡逻 / 休息点走位、双层与多层挂机、安全区回拉、瞬移微调
    全部走这一套，保证「全链路」换向的节奏一致，不会某条路径还是即松即按。

    只有真的换向（旧键与新键相反，或模型朝向与目标相反）才产生停顿；
    同向补按 / 首次起步直接返回 False，由调用方按需叠加起步反应延迟。

    old_key    旧方向键；None = 从 state 推断，"" = 明确没有旧键
    release    松旧键的回调（双层挂机传自己的实现）；None = _release_dir
    tap_key    过冲反按的方向；None = 旧键或模型朝向
    pivot_pair 枢轴间隔（毫秒区间）；None = human_turn_windup_ms
    返回 True 表示真的执行了一次转身过渡。
    """
    if old_key is None:
        old_key = state.get("dir_held") or state.get("plat_dir")
    facing = _known_facing(state)
    reverse = bool(old_key and old_key != new_key)
    # 没有按住旧键、但模型朝向与目标相反：同样算一次真实转身
    facing_reverse = (not reverse and facing in ("left", "right")
                      and facing != new_key)
    if not (CONFIG.get("human_enabled", False) and (reverse or facing_reverse)):
        return False
    _hms = 0.0          # 本次转身总耗时（ms），供「拟人化」统计
    if reverse:
        # 1) 惯性跟随：旧方向还在走，不是松键后原地等识别节拍
        follow = _rand_ms(CONFIG.get("human_turn_follow_ms", (0, 0)))
        if follow > 0:
            _hms += follow * 1000.0
            _diag(f"[拟人化] 转身惯性 {follow*1000:.0f}ms"
                  f"（{old_key.upper()}→{new_key.upper()}）")
            sleep(follow)
    # 2) 收脚 + 极短枢轴间隔（只留收脚/转向时间，不叠按帧计的站立等待）
    if release is None:
        _release_dir(state, "转身" if reverse else "朝向修正")
    else:
        try:
            release()
        except Exception:
            pass
    pivot = pivot_pair or CONFIG.get("human_turn_windup_ms") or (0, 0)
    gap = _rand_ms(pivot)
    if gap > 0:
        _hms += gap * 1000.0
        _diag(f"[拟人化] 转身枢轴 {gap*1000:.0f}ms（→{new_key.upper()}）")
        sleep(gap)
    # 3) 可选过冲反按：朝旧方向轻轻碰一下再转向（默认关）
    ovs = float(CONFIG.get("human_turn_overshoot_tap_ms", 0) or 0)
    back = tap_key or old_key or facing
    if (ovs > 0 and back in ("left", "right")
            and random.random() < float(
                CONFIG.get("human_turn_overshoot_prob", 0.3))):
        try:
            _tap_key(back, f"换向反按 {back.upper()}", ovs)
            _hms += ovs
        except Exception as exc:
            log(f"换向反按 {back.upper()} 失败（忽略）：{exc}")
    _human_stat("turn", _hms)
    return True


def _press_dir(state, key, reason=""):
    """连续按住方向键：只在方向切换时重新 down，中间不松键。

    全链路拟人化转身（human_enabled）统一交给 _human_turn_transition：
    - 需要反向时，先让旧方向继续走一小段 human_turn_follow_ms（人还在移动，
      不是松键后站着等识别帧），再收脚；
    - 松旧键后只留 human_turn_windup_ms 的极短枢轴间隔就按新键，动作连续；
    - 朝向已知且与目标一致时不做额外转身停顿，直接按住；
    - 可选过冲反按（human_turn_overshoot_tap_ms，默认关）。
    逐帧维持按住时不走这里，不会给持续纠偏叠加迟滞。
    """
    if state.get("jc_suppress"):
        return
    if state.get("dir_held") == key and state.get("plat_dir") == key:
        return
    old_key = state.get("dir_held") or state.get("plat_dir")
    if CONFIG["human_enabled"]:
        if not _human_turn_transition(state, key, old_key=old_key):
            # 非转身（首次起步 / 同向补按）才加一次反应延迟；拟人化转身已经
            # 等过惯性 + 枢轴，再叠一层只会变成「转身后站着不动」的卡顿。
            sleep(_rand_ms(CONFIG["platform_press_reaction_ms"]))
    else:
        _release_dir(state, "切换方向" if old_key else "")
        if old_key:
            sleep(_rand_ms(CONFIG["platform_turn_gap_ms"]))
        sleep(_rand_ms(CONFIG["platform_press_reaction_ms"]))
    try:
        kb.down(key)
        state["dir_held"] = key
        state["plat_dir"] = key
        # 按下方向键后角色会立刻转向该侧：同步朝向，供攻击/后续转身判断使用；
        # 下一帧 realme 后缀会再校正。
        state["realme_facing"] = key
        state["realme_facing_at"] = time.monotonic()
        state["facing_cmd_at"] = time.monotonic()
        _diag(f"平台连续移动：按住 {key}" + (f"（{reason}）" if reason else ""))
    except Exception as exc:
        state["dir_held"] = None
        state["plat_dir"] = None
        log(f"按住方向键 {key} 失败（忽略）：{exc}")


def _release_dir(state, reason="", immediate=False):
    """松开当前按住的方向键（连续按住版）；重复调用安全。"""
    key = state.get("dir_held") or state.get("plat_dir")
    state["plat_dir"] = None
    if not key:
        state["dir_held"] = None
        return
    # 记下最后一次真正松开的方向，供「移动→攻击」判断是否已经朝向目标，
    # 刚松开同方向时不再补一次 100~200ms 的方向点按。
    state["last_dir_released"] = key
    state["last_dir_released_at"] = time.monotonic()
    if not immediate:
        _rj = _human_release_jitter_s()
        if _rj > 0.0:
            sleep(_rj)
    try:
        kb.up(key)
        _diag(f"已松开方向键 {key}" + (f"（{reason}）" if reason else ""))
    except Exception as exc:
        # 被强杀时由脚本宿主 release_all 兜底
        log(f"松开方向键 {key} 失败（停止时会兜底释放）：{exc}")
    finally:
        state["dir_held"] = None


def _release_teleport_key(state, reason=""):
    """松开可能还按着的瞬移键；只在实际按住时发 up，重复调用安全。

    瞬移是单次点按，正常流程在 _do_patrol_teleport 的 finally 里已抬起；
    这里兜底急停/异常时不会把 g 永久留在按下状态。
    """
    if not state.get("tp_g_held"):
        return
    key = str(CONFIG["teleport_key"] or "g")
    try:
        kb.up(key)
        _diag(f"已松开瞬移键 {key}" + (f"（{reason}）" if reason else ""))
    except Exception as exc:
        log(f"松开瞬移键 {key} 失败（停止时会兜底释放）：{exc}")
    finally:
        state["tp_g_held"] = False


def _release_inputs(state, reason=""):
    """停机/接管兜底（T7 零拟人延迟）：先取消非阻塞后台巡路线程，再立即释放全图驱动键、攻击/方向/跳跃/瞬移/定时/吃药键。"""
    _fsm = state.get("fullmap_fsm") if isinstance(state, dict) else None
    if _fsm is not None and hasattr(_fsm, "cancel_async"):
        try:
            _fsm.cancel_async()
        except Exception:
            pass
    for _tk in list((state.get("timed_held") or {}).keys()):
        try:
            kb.up(_tk)
        except Exception:
            pass
    state["timed_held"] = {}
    _z_release(state, reason, immediate=True)
    _dl_release_dirs(state)
    _release_dir(state, reason, immediate=True)
    _release_rest_jump(state, reason)
    _release_teleport_key(state, reason)
    _release_potion(state, reason)
    # P1-B3: 同步释放全图 MotionDriver 持键及跳跃键，防止全图巡路期间被接管/退出漏松键
    _motion = globals().get("_FULLMAP_MOTION")
    _driver = getattr(_motion, "driver", None)
    if _driver is not None and hasattr(_driver, "release_held"):
        try:
            _driver.release_held()
        except Exception:
            pass
    _jkey = str(getattr(_motion, "jump_key", None)
                or CONFIG.get("jump_key") or "alt").strip().lower()
    if _jkey:
        try:
            kb.up(_jkey)
        except Exception:
            pass


def _reset_transient_combat_and_motion_state(state) -> None:
    """P1-H5: 暂停/重连接管时清空追怪锁、瞬移待判、旧速度估计与追踪缓存，防止恢复首帧被旧状态拉扯。"""
    if not isinstance(state, dict):
        return
    for _k in ("patrol_lock", "patrol_new", "patrol_tp_pending",
               "speed_est", "plat_seq", "plat_me"):
        state[_k] = None
    _hist = state.get("dl_cx_hist")
    if isinstance(_hist, list):
        _hist.clear()
    elif hasattr(_hist, "clear"):
        try:
            _hist.clear()
        except Exception:
            pass
    _reset_after_teleport(state)


def _hard_release_move_keys(state, reason=""):
    """安全区返回/巡路动作收尾专用：物理松开全部仍按着的方向键并清空跟踪状态。

    _tap_dir_once / 瞬移等路径直接 kb.down 后若 up 失败，按键会卡在游戏里、
    且不在 dir_held/dl_dirs 里，普通 _release_inputs 松不掉 → 残留的 right
    与安全区返回的 left 互相抵消，角色原地不动甚至继续往外走。
    现在全图 MotionDriver 自己追踪物理按住的键（held_keys/release_held），
    只对真实按住的键补发 up；不再每帧无条件对四个方向键发空 up（25Hz×4 条输入帧）。
    """
    _z_release(state, reason, immediate=True)
    try:
        _release_rest_jump(state, reason)
    except Exception:
        pass
    try:
        _release_teleport_key(state, reason)
    except Exception:
        pass
    # state 里登记的方向键（其它模式/裸 kb.down 路径）先收集，清空后拿不到
    _state_held = set()
    for _sk in ("dir_held", "plat_dir"):
        _sv = state.get(_sk)
        if _sv in _DL_HOLD_KEYS:
            _state_held.add(_sv)
    for _sv in (state.get("dl_dirs") or ()):
        if _sv in _DL_HOLD_KEYS:
            _state_held.add(_sv)
    state["dir_held"] = None
    state["plat_dir"] = None
    state.setdefault("dl_dirs", set()).clear()
    motion = globals().get("_FULLMAP_MOTION")
    driver = getattr(motion, "driver", None)
    if driver is not None and hasattr(driver, "release_held"):
        # driver 追踪的键 + state 登记的键取并集释放；同时收尾方向区间，
        # 否则下一帧会把已松开的旧方向误当成仍在惯性移动，标定的 dir 也会失真。
        try:
            _released = set(driver.release_held() or ())
        except Exception:
            _released = set()
        for key in sorted(_state_held - _released):
            try:
                kb.up(key)
            except Exception:
                pass
        return
    # 兜底（驱动不支持按键追踪 / 尚未创建）：维持旧行为四个方向全补发
    for key in _DL_HOLD_KEYS:
        try:
            kb.up(key)
        except Exception:
            pass
    if driver is not None and hasattr(driver, "force_release"):
        driver.force_release()
    elif driver is not None and hasattr(driver, "_held"):
        driver._held = None


_MM_SNAPSHOT_CACHE = {"at": 0.0, "snap": None}
_MM_SNAPSHOT_TTL_S = 0.025      # 同一控制循环内复用 25ms：走位 10ms 循环每圈最多读一次盘


def _minimap_snapshot():
    """读取宿主发布的小地图状态（黄菱形/红圆/橙圆）；没有就返回 None。

    走位等阻塞循环每 10ms 会调多个 getter（pos/platform/snapped/scale…），
    每个 getter 都走这里；MinimapAPI.latest 每次都是 open+json.load 读盘，
    不做缓存时约 800+ 次/秒。这里按 25ms 复用同一快照，把读盘降到 ≤40 次/秒。
    """
    api = globals().get("minimap")
    if api is None:
        return None
    now = time.monotonic()
    if now - float(_MM_SNAPSHOT_CACHE.get("at") or 0.0) < _MM_SNAPSHOT_TTL_S:
        return _MM_SNAPSHOT_CACHE.get("snap")
    try:
        snap = api.latest(CONFIG["max_age_ms"])
    except Exception as exc:
        _log_once_platform("minimap_error", f"读取小地图状态失败（忽略）：{exc}")
        snap = None
    _MM_SNAPSHOT_CACHE["at"] = now
    _MM_SNAPSHOT_CACHE["snap"] = snap
    return snap


def _log_once_platform(key, text):
    if key in _PLATFORM_LOGGED:
        return
    _PLATFORM_LOGGED.add(key)
    log(text)


# ---- 小地图帧率需求（脚本 → 宿主，单向） ---- #
# 宿主读取 app/runtime_demand.json 后动态调整小地图 CV 节拍。
# 爬绳/切层需要高帧率（跳跃滞空只有约 0.5s），走位/站桩可以降频省 CPU。
# 宿主源码运行时 app_dir() = outputs/（与 minimap_state.json 同目录），
# 脚本在 outputs/examples，所以需求文件写到上一级 outputs/。
_MINIMAP_DEMAND_PATH = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "runtime_demand.json"))


def _minimap_demand_hz(state, mode) -> float:
    """小地图帧率需求（Hz）：#8 起任何状态/模式都不再降频，固定给上限 30。

    旧逻辑按 jc 2Hz / 攻击 10Hz / 走位 15Hz / 爬绳 30Hz 分档降频，巡路走位与跳抓
    实际只拿到 12~15Hz 观测，滞后被拉长；现在宿主也不再按此限帧，来帧就算。
    """
    return 30.0


def _publish_minimap_demand(state, hz: float) -> None:
    """把帧率需求 + realme 锚点门控椭圆原子写盘（0.1s 节流）。"""
    now = time.monotonic()
    hz = float(hz)
    prev = float(state.get("mm_demand_hz") or 0.0)
    gate = state.get("rp_gate")
    gatev = ([round(float(v), 1) for v in gate]
             if gate is not None and len(gate) == 4 else None)
    if (abs(prev - hz) < 0.1
            and gatev == (state.get("mm_demand_gate") or None)
            and now - float(state.get("mm_demand_at") or 0.0) < 0.1):
        return
    state["mm_demand_hz"] = hz
    state["mm_demand_gate"] = gatev
    state["mm_demand_at"] = now
    try:
        tmp = _MINIMAP_DEMAND_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"minimap_hz": hz, "realme_gate": gatev,
                       "updated_at": time.time()}, fh)
        os.replace(tmp, _MINIMAP_DEMAND_PATH)
    except OSError:
        return


def _mm_diag_text(mm) -> str:
    """把宿主发布的黄菱形丢失诊断（哪条判据没过）拼进同一条日志。"""
    diag = getattr(mm, "diag", None) or {}
    if not diag:
        return ""
    best = diag.get("best") or {}
    if best:
        return (f"；诊断：黄斑 {diag.get('color_components', 0)} 个，最强候选 "
                f"{best.get('w')}×{best.get('h')} area={best.get('area')} "
                f"extent={best.get('extent')} 顶点={best.get('vertices')} "
                f"白心={'是' if best.get('white_core') else '否'}，未通过="
                f"{'/'.join(best.get('fails') or ['无'])}")
    return (f"；诊断：区域 {diag.get('zone')} 内没有黄色连通域"
            f"（面积允许 {diag.get('area_min')}~{diag.get('area_max')}）")


_ATK_DIAG_INTERVAL_S = 2.0


def _attack_diag(state, branch: str, *, in_circle=None, dist=None) -> None:
    """平台路径的节流诊断：每 2 秒最多一行，只读状态，不影响任何判定。

    内容：最终分支、probe 结果与 realme 来源、选中怪物距离、me 是否在容错圈、
    jc 抑制、Z 当前是否按住、寻怪用的 realme 来源。
    """
    now = time.monotonic()
    if now - float(state.get("atk_diag_at") or 0.0) < _ATK_DIAG_INTERVAL_S:
        return
    state["atk_diag_at"] = now
    probe = state.get("probe_diag") or {}
    if probe:
        probe_txt = (f"{'命中' if probe.get('has') else '未命中'}"
                     f"(seq {probe.get('seq')})")
        if probe.get("why"):
            probe_txt += f" {probe.get('why')}"
    else:
        probe_txt = "本帧未调用"
    if dist is None and probe.get("mbox") and probe.get("rbox"):
        mb, rb = probe["mbox"], probe["rbox"]
        dist = math.hypot((mb[0] + mb[2]) / 2.0 - (rb[0] + rb[2]) / 2.0,
                          (mb[1] + mb[3]) / 2.0 - (rb[1] + rb[3]) / 2.0)
    lock = state.get("attack_lock") or {}
    lock_box = lock.get("box")
    if lock_box:
        lcx, lcy = _box_center(lock_box)
        lock_txt = f"({lcx:.0f},{lcy:.0f})"
    else:
        lock_txt = "-"
    pred = state.get("atk_predict_xy")
    pred_txt = "-" if not pred else f"({float(pred[0]):.0f},{float(pred[1]):.0f})"
    ady = state.get("atk_dy")
    ady_txt = "-" if ady is None else f"{float(ady):.0f}px"
    _diag(f"[攻击诊断] 分支={branch}"
        f"｜realme来源(probe)={probe.get('source') or '-'}"
        f"｜probe={probe_txt}"
        f"｜选中怪物距离={'-' if dist is None else f'{float(dist):.0f}px'}"
        f"｜圈内={'-' if in_circle is None else ('是' if in_circle else '否')}"
        f"｜jc_suppress={'是' if state.get('jc_suppress') else '否'}"
        f"｜z_held={'是' if state.get('z_held') else '否'}"
        f"｜攻击键={_attack_key_for_state(state).upper()}"
        f"({'按住' if state.get('z_held') else '未按'})"
        f"｜范围内怪数={int(state.get('attack_hit_count', 0) or 0)}"
        f"｜锁定方向={(state.get('attack_lock') or {}).get('key') or '-'}"
        f"｜锁定={lock_txt}"
        f"｜换目标原因={state.get('atk_switch_reason') or '-'}"
        f"｜预测={pred_txt}"
        f"｜纵向差={ady_txt}"
        f"｜退避={'是' if state.get('atk_retreat') else '否'}"
        f"｜锁定次数={int(state.get('atk_count', 0))}"
        f"｜realme诊断={probe.get('realme_diag') or '-'}"
        f"｜寻怪realme来源={state.get('patrol_target_source') or '-'}")


def _point_to_mm_px(mm, point):
    """把 {nx,ny} 或 {x,y,zone_w,zone_h} 换成当前小地图局部像素；无效返回 None。"""
    if not isinstance(point, dict):
        return None
    size = getattr(mm, "size", None) or (0, 0)
    zw, zh = int(size[0]), int(size[1])
    if zw <= 0 or zh <= 0:
        return None
    nx, ny = point.get("nx"), point.get("ny")
    if nx is not None and ny is not None:
        return float(nx) * zw, float(ny) * zh
    px, py = point.get("x"), point.get("y")
    if px is None or py is None:
        return None
    sw = int(point.get("zone_w") or zw) or zw
    sh = int(point.get("zone_h") or zh) or zh
    return float(px) * zw / sw, float(py) * zh / sh


def _platform_target(mm, settings):
    """平台中心换算成当前小地图局部像素；未设置返回 None。"""
    center = settings.get("center") or CONFIG["platform_center"] or {}
    return _point_to_mm_px(mm, center)


def _tap_jump(reason: str, state=None) -> bool:
    """补跳一次；启动缓冲期/已挂绳时直接跳过，返回是否真的跳了。"""
    if state is not None and state.get("dl_on_rope"):
        _diag(f"已挂在绳子上，取消补跳：{reason}")
        return False
    try:
        grace = float(CONFIG.get("jump_startup_grace_s", 2.0) or 0.0)
    except (TypeError, ValueError):
        grace = 0.0
    if grace > 0.0 and time.monotonic() - _SCRIPT_START_AT < grace:
        _diag(f"启动 {grace:.1f}s 内不补跳：{reason}")
        return False
    key = str(CONFIG["jump_key"] or "c")
    try:
        # 区间直传，由 _tap_key 内一次采样（此前先 _jump_hold_ms 采样再
        # 经 _tap_key 二次右偏，方差叠加导致按住时长过散）
        _tap_key(key, f"补跳 {key.upper()}",
                 CONFIG.get("platform_jump_hold_ms") or (100.0, 200.0))
        _diag(f"平台移动卡住（{reason}），补跳 {key.upper()}")
        return True
    except Exception as exc:
        log(f"补跳 {key.upper()} 失败（忽略）：{exc}")
        return False


def _jump_state(state) -> dict:
    st = state.get("jump_state")
    if not isinstance(st, dict):
        st = {}
        state["jump_state"] = st
    return st


def _reset_jump_state(state, reason: str = "") -> None:
    """清掉补跳等待/收益统计；skip_until（暂停补跳）保留。"""
    st = _jump_state(state)
    st.update({"pending": False, "mode": None, "pre_dist": None, "pre_dy": None,
               "pre_seq": None, "at": 0.0, "count": 0, "no_gain": 0,
               "last_gain": None})
    if reason:
        _diag(f"补跳状态已重置（{reason}）")


def _do_platform_jump(state, dist, dy, seq, reason, *, patrol,
                      keep_dir=False, wait_for_mm=True, mode="move") -> bool:
    """执行一次补跳。

    - keep_dir=True：巡逻边走边跳，不松方向键、不进入“等下一帧评估”的阻塞；
    - wait_for_mm=True：补跳后等到新的小地图帧再继续决策（平台/巡逻走位）；
    - mode 用于区分“走位补跳”和“平台中心垂直补跳”，避免互相评估。
    """
    st = _jump_state(state)
    now = time.monotonic()
    if state.get("dl_on_rope"):
        return False           # 在绳子上：任何补跳都等于主动下绳
    if keep_dir:
        if not CONFIG.get("jump_budget_enabled", True):
            return _tap_jump(reason, state)
        if now < float(st.get("skip_until") or 0.0):
            _diag(f"补跳暂停中，跳过低优先级补跳：{reason}")
            return False
        if not _tap_jump(reason, state):
            return False
        st["count"] = int(st.get("count", 0)) + 1
        return True
    if now < float(st.get("skip_until") or 0.0):
        _diag(f"补跳暂停中，跳过：{reason}")
        return False
    _release_dir(state, "补跳前松开方向键")
    if not _tap_jump(reason, state):
        return False
    st.update({"pending": True, "mode": mode, "pre_dist": float(dist),
               "pre_dy": float(dy), "pre_seq": seq, "at": now})
    st["count"] = int(st.get("count", 0)) + 1
    if wait_for_mm:
        state["plat_wait_after_jump"] = True
        state["plat_jump_seq"] = seq
    return True


def _eval_platform_jump(state, dist, seq, *, patrol, mode="move") -> None:
    """新识别帧到达后评估上次补跳有没有缩短距离；连续无效则暂停/放弃。"""
    st = _jump_state(state)
    if not CONFIG.get("jump_budget_enabled", True):
        st["pending"] = False
        return
    if not st.get("pending") or st.get("mode") != mode:
        return
    if seq is None or seq == st.get("pre_seq"):
        return
    st["pending"] = False
    try:
        gain = float(st.get("pre_dist") or 0.0) - float(dist)
    except (TypeError, ValueError):
        gain = 0.0
    key = "patrol_jump_min_gain_px" if patrol else "platform_jump_min_gain_px"
    min_gain = max(0.0, float(CONFIG.get(key, 1.0)))
    if gain >= min_gain:
        st["no_gain"] = 0
        st["last_gain"] = gain
        _diag(f"补跳有效：距离缩短 {gain:.1f}px（阈值 {min_gain:g}px）")
        return
    st["no_gain"] = int(st.get("no_gain", 0)) + 1
    limit = max(1, int(CONFIG.get("platform_jump_no_gain_limit", 3)))
    _diag(f"补跳未见效：{st['no_gain']}/{limit}（收益 {gain:+.1f}px）")
    if st["no_gain"] < limit:
        return
    st["no_gain"] = 0
    if patrol:
        skip_s = max(0.0, float(CONFIG.get("patrol_jump_skip_s", 8.0)))
        lock = state.get("patrol_lock") or {}
        if lock.get("box") is not None:
            _patrol_skip_add(state, lock["box"], skip_s)
            _diag(f"[巡逻] 连续 {limit} 次补跳没有缩短距离，"
                f"放弃该目标 {skip_s:.0f}s")
        _patrol_clear_lock(state, "补跳无收益")
    else:
        wait_s = max(0.0, float(CONFIG.get("platform_jump_abandon_s", 8.0)))
        st["skip_until"] = time.monotonic() + wait_s
        log(f"[补跳] 连续 {limit} 次没有缩短距离，暂停补跳 {wait_s:.0f}s")


def _nearest_monster_dy(snap, state, mm):
    """平台中心用：找水平方向在攻击范围内、纵向最近的 monster，返回其 dy。

    dy = monster.y - realme.y（屏幕像素，负数表示怪物在角色上方）。没有合格目标
    或 realme 不可用时返回 None。
    """
    if snap is None:
        return None
    thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
    truth = _outer_class_dets(snap, REALME, thr)
    truth = _realme_prior_filter(state, snap, truth, mm)
    _source, box, _reason, _used = _realme_resolve(
        state, snap, truth, thr, mm, True)
    if box is None:
        return None
    rx, ry = _box_center(box)
    try:
        reach = max(float(ATTACK_RANGE.get("left", 0.0)),
                    float(ATTACK_RANGE.get("right", 0.0)))
    except (TypeError, ValueError):
        reach = 0.0
    reach = max(1.0, reach)
    rh = max(0.0, float(box[3]) - float(box[1]))
    try:
        max_gap = float(CONFIG.get("platform_center_jump_max_gap_px", 40.0) or 0.0)
    except (TypeError, ValueError):
        max_gap = 40.0
    best = None
    for monster in _outer_class_dets(snap, MONSTER):
        try:
            mb = tuple(float(v) for v in monster.screen_xyxy)
        except (TypeError, ValueError):
            continue
        if _attack_blacklist_hit(state, mb):
            continue
        mx, my = _box_center(mb)
        if abs(mx - rx) > reach:
            continue
        dy = my - ry
        if max_gap > 0.0:
            # 只对“跳一下可能够到”的怪补跳：按框边缘算纵向间隙，
            # 另一层/远处的怪间隙很大，跳也够不到，不要触发补跳。
            mh = max(0.0, mb[3] - mb[1])
            gap = max(0.0, abs(dy) - (rh + mh) / 2.0)
            if gap > max_gap:
                continue
        if best is None or abs(dy) < abs(best):
            best = dy
    return best


def _maybe_center_vertical_jump(state, snap, mm, now) -> None:
    """平台中心：攻击 probe 没命中时，按纵向差补跳对位（带收益评估）。"""
    st = _jump_state(state)
    dy = _nearest_monster_dy(snap, state, mm)
    if st.get("pending") and st.get("mode") == "center":
        if dy is not None:
            _eval_platform_jump(state, abs(dy), getattr(snap, "seq", None),
                                patrol=False, mode="center")
    if not CONFIG.get("jump_budget_enabled", True):
        return
    if dy is None or st.get("pending"):
        return
    try:
        threshold = max(0.0, float(CONFIG.get("platform_center_jump_dy_px", 12.0)))
    except (TypeError, ValueError):
        threshold = 12.0
    if threshold <= 0.0 or abs(dy) <= threshold:
        return
    if now < float(state.get("platform_next_jump", 0.0)):
        return
    state["platform_next_jump"] = now + _rand_s(
        CONFIG["platform_jump_cooldown_s"])
    _do_platform_jump(state, abs(dy), dy, getattr(snap, "seq", None),
                      f"平台中心纵向偏差 {dy:+.0f}px", patrol=False,
                      wait_for_mm=False, mode="center")


def _rest_jump_key() -> str:
    return str(CONFIG["jump_key"] or "c")


def _hold_rest_jump(state) -> None:
    """前往休息点期间持续按住跳跃键（只 down 一次，重复调用安全）。"""
    if state.get("rest_jump_held"):
        return
    key = _rest_jump_key()
    if CONFIG.get("human_enabled", True):
        sleep(_rand_ms(CONFIG.get("human_move_start_ms", (80, 240))))
    try:
        kb.down(key)
        state["rest_jump_held"] = True
        _diag(f"前往休息点：持续按住跳跃键 {key.upper()}")
    except Exception as exc:
        state["rest_jump_held"] = False
        log(f"按住跳跃键 {key.upper()} 失败（忽略）：{exc}")


def _release_rest_jump(state, reason: str = "") -> None:
    """松开前往休息点时按住的跳跃键；重复调用安全。

    离开前往阶段、到达、关闭休息点、停止/异常退出都必须调用，保证不卡键。
    """
    if not state.get("rest_jump_held"):
        state["rest_jump_held"] = False
        return
    key = _rest_jump_key()
    try:
        kb.up(key)
        _diag(f"已松开跳跃键 {key}" + (f"（{reason}）" if reason else ""))
    except Exception as exc:
        log(f"松开跳跃键 {key} 失败（停止时会兜底释放）：{exc}")
    finally:
        state["rest_jump_held"] = False


def _repress_rest_jump(state, reason: str) -> None:
    """持续按住期间卡住：短暂松开再按下触发下一跳，最终仍可被正常释放。"""
    key = _rest_jump_key()
    try:
        if state.get("rest_jump_held"):
            kb.up(key)
        sleep(_human_hold_s(0.03, sigma=0.25))
        kb.down(key)
        state["rest_jump_held"] = True
        _diag(f"前往休息点卡住（{reason}）：重按跳跃键 {key.upper()}")
    except Exception as exc:
        state["rest_jump_held"] = False
        log(f"重按跳跃键 {key.upper()} 失败（忽略）：{exc}")


def _jitter_duration(base_s: float, pct: float = 0.15) -> float:
    """基准时长 ±pct 的随机实际时长（秒），最小 1s；每次调用重新随机。

    拟人化开启时按右偏对数正态采样，且**中位数=基准**（不是均值）：多数时候
    略短于基准、偶尔明显拖长，和人类「歇一会儿」的时长分布一致；关闭时均匀。
    """
    base = max(1.0, float(base_s))
    pct = max(0.0, min(0.9, float(pct)))
    lo, hi = base * (1.0 - pct), base * (1.0 + pct)
    if hi <= lo:
        return base
    if not (CONFIG.get("human_enabled", True)
            and CONFIG.get("human_lognorm_enabled", True)):
        return max(1.0, random.uniform(lo, hi))
    return max(1.0, _rand_lognorm_s(base, 0.35, lo, hi))


_REST_LOG_INTERVAL_S = 5.0


def _rest_conf(settings):
    """休息点配置：界面设置优先，回落到 CONFIG。"""
    enabled = settings.get("rest_enabled", CONFIG["rest_enabled"])
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    point = settings.get("rest_point")
    if not isinstance(point, dict):
        point = CONFIG["rest_point"]

    def _num(key, lo, hi):
        try:
            return max(lo, min(hi, float(settings.get(key, CONFIG[key]))))
        except (TypeError, ValueError):
            return float(CONFIG[key])

    return (bool(enabled), point,
            _num("rest_grind_s", 1.0, 86400.0),
            _num("rest_rest_s", 1.0, 86400.0),
            _num("rest_arrive_px", 0.5, 200.0),
            _num("rest_radius_px", 0.5, 100.0),
            _num("rest_jump_start_px", 0.0, 1000.0),
            _num("rest_jitter_pct", 0.0, 0.9))


def _rest_offsets(mm, target):
    """当前角色相对休息点的误差 (dx, dy)；坐标/角色不可用时返回 None。"""
    if mm is None or getattr(mm, "me", None) is None or target is None:
        return None
    me = mm.me
    return (float(me["cx"]) - float(target[0]),
            float(me["cy"]) - float(target[1]))


def _rest_travel(state, mm, tx: float, ty: float, radius: float, now: float):
    """同时修正 X/Y 走向休息点范围；返回 (是否在范围内, dx, dy)。

    X：沿用平台连续按住的 seq 决策 / 速度在线估计 / blind 提前量。
    跳跃：先「接近」阶段只普通走位；水平距离进入 rest_jump_start_px 后才
       切到「跳跃靠近」持续按跳（目标在下方时松开下落）。返回同规则。
    休息点按半径 radius 的圆当范围。
    """
    me = mm.me
    dx = float(me["cx"]) - float(tx)
    dy = float(me["cy"]) - float(ty)
    radius = max(1.0, float(radius))
    if dx * dx + dy * dy <= radius * radius:
        _release_dir(state, "已进入休息点范围")
        state["rest_seq"] = None
        state["rest_stuck_t0"] = None
        state["rest_stuck_n"] = 0
        state["rest_wait_after_jump"] = False
        state["rest_detour_until"] = 0.0
        return True, dx, dy

    # 需要下落却卡住时，短时反向走一小段找落脚点
    detour_until = float(state.get("rest_detour_until") or 0.0)
    if detour_until > now:
        _release_rest_jump(state, "绕行找下落点")
        return False, dx, dy
    if detour_until:
        state["rest_detour_until"] = 0.0
        _release_dir(state, "绕行结束")

    seq = getattr(mm, "seq", None)
    # 补跳后等一帧新识别结果，避免用旧位置立刻继续按
    if state.get("rest_wait_after_jump"):
        if seq is None or seq == state.get("rest_jump_seq"):
            return False, dx, dy
        state["rest_wait_after_jump"] = False
    # 同一识别帧只维持按键状态，不重复决策
    if seq is not None and seq == state.get("rest_seq"):
        return False, dx, dy
    if seq is not None:
        state["rest_seq"] = seq

    enter_px = float(CONFIG["platform_hold_enter_px"])
    dir_dead = max(1.0, min(enter_px, radius * 0.6))
    y_dead = max(1.0, radius * 0.5)
    need_up = dy > y_dead          # y 向下：角色比目标更靠下 → 需要上跳
    need_down = dy < -y_dead       # 角色比目标更靠上 → 需要下落

    # 水平速度在线估计（与平台挂机同一套）
    held = state.get("plat_dir")
    last = state.get("plat_me")
    last_t = float(state.get("plat_me_at") or 0.0)
    if (held and last and CONFIG["speed_adapt"] and now - last_t > 0.05):
        moved = ((last[0] - float(me["cx"])) if held == "left"
                 else (float(me["cx"]) - last[0]))
        if moved > 0.15:
            meas = moved / (now - last_t)
            prev = float(state.get("speed_est") or CONFIG["speed_px_per_sec"])
            alpha = float(CONFIG["speed_alpha"])
            state["speed_est"] = _clamp(
                alpha * meas + (1.0 - alpha) * prev, 3.0, 20.0)
    state["plat_me"] = (float(me["cx"]), float(me["cy"]))
    state["plat_me_at"] = now

    speed = float(state.get("speed_est") or CONFIG["speed_px_per_sec"])
    blind = max(0.0, speed * float(CONFIG["platform_blind_s"]))
    release_band = max(float(CONFIG["platform_hold_release_px"]),
                       float(CONFIG["platform_deadband_px"]), blind)
    release_band = min(release_band, max(1.0, radius * 0.5))
    start_dir = ("left" if dx > 0 else "right") if abs(dx) > dir_dead else None
    if held is not None:
        same_dir = ((dx > 0 and held == "left") or (dx < 0 and held == "right"))
        if abs(dx) <= release_band or (not same_dir and start_dir is None):
            _release_dir(state, "水平到位" if same_dir else "回到死区")
            held = None
        elif not same_dir:
            # 需要转身：不提前松键，交给 _press_dir 做「惯性跟随→收脚→转向」
            # 的连续过渡，避免松键后原地等识别节拍。
            held = None
    if held is None and start_dir is not None:
        _press_dir(state, start_dir,
                   f"距休息点 dx={dx:+.1f} dy={dy:+.1f}")
        held = start_dir

    # 阶段：先普通走位接近；水平进入 jump_start_px 后才持续跳跃靠近
    jump_start = float(CONFIG.get("rest_jump_start_px", 40.0))
    near = abs(dx) <= max(1.0, jump_start)
    state["rest_move_phase"] = "跳跃靠近" if near else "接近"
    if near:
        if need_down:
            _release_rest_jump(state, "目标在下方，先下落")
        else:
            _hold_rest_jump(state)
    else:
        # 接近阶段不按跳跃，避免一路跳过去
        _release_rest_jump(state, "接近阶段不跳")

    # 卡住：窗内 |dx|+|dy| 没有缩短就处理
    moving = held is not None or need_up or need_down
    if moving:
        if state.get("rest_stuck_t0") is None:
            state["rest_stuck_t0"] = now
            state["rest_stuck_dist"] = abs(dx) + abs(dy)
        elif now - float(state["rest_stuck_t0"]) >= CONFIG["platform_stuck_window_s"]:
            progressed = float(state.get("rest_stuck_dist",
                                         abs(dx) + abs(dy))) - (abs(dx) + abs(dy))
            if progressed < 1.0:
                state["rest_stuck_n"] = int(state.get("rest_stuck_n", 0)) + 1
            else:
                state["rest_stuck_n"] = 0
            state["rest_stuck_t0"] = now
            state["rest_stuck_dist"] = abs(dx) + abs(dy)
            if state["rest_stuck_n"] >= CONFIG["platform_stuck_attempts"]:
                state["rest_stuck_n"] = 0
                state["rest_stuck_t0"] = None
                if need_down:
                    # 目标在下方但踩不到：反向走一段找下落点
                    _release_rest_jump(state, "卡住，反向找下落点")
                    reverse = "left" if dx >= 0 else "right"
                    _press_dir(state, reverse, "卡住反向找下落点")
                    state["rest_detour_until"] = now + _rest_detour_s()
                elif near:
                    _repress_rest_jump(state, "跳跃靠近连续没有进展")
                    state["rest_wait_after_jump"] = True
                    state["rest_jump_seq"] = seq
                else:
                    # 接近阶段卡住：只补跳一次，不进入持续跳跃
                    _tap_jump("接近阶段卡住，补跳一次", state)
                    state["rest_wait_after_jump"] = True
                    state["rest_jump_seq"] = seq
    else:
        state["rest_stuck_t0"] = None
        state["rest_stuck_n"] = 0
    return False, dx, dy


def _rest_tick(state, snap, mm, settings) -> bool:
    """休息点状态机；返回 True 表示本帧由休息接管，调用方不要再跑平台/巡逻。

    阶段：grind（按当前模式挂机）→ going（水平走到休息点 X）→ resting（休息）。
    两个时长每次都按基准 ±rest_jitter_pct 重新随机，日志带本次实际时长。
    """
    state.setdefault("rest_phase", "grind")
    state.setdefault("rest_since", 0.0)
    state.setdefault("rest_dur", 0.0)
    state.setdefault("rest_jumped", False)
    state.setdefault("rest_log_at", 0.0)
    state.setdefault("rest_seq", None)
    state.setdefault("rest_point_px", None)

    (enabled, point, grind_s, rest_s,
     arrive_px, radius_px, jump_start_px, jitter_pct) = _rest_conf(settings)
    phase = str(state.get("rest_phase") or "grind")
    if not enabled:
        if phase in ("going", "resting"):
            _release_inputs(state, "休息点已关闭")
            log("[休息] 已关闭：恢复纯挂机")
        else:
            # 兜底：挂机阶段若还残留跳跃按住状态也要松开
            _release_rest_jump(state, "休息点已关闭")
        state["rest_phase"] = "grind"
        state["rest_since"] = 0.0
        state["rest_dur"] = 0.0
        state["rest_jumped"] = False
        state["rest_returning"] = False
        state["rest_pause_at"] = 0.0
        state["rest_log_at"] = 0.0
        state["rest_point_px"] = None
        return False

    now = time.monotonic()
    target = _point_to_mm_px(mm, point) if mm is not None else None
    if target is not None:
        state["rest_point_px"] = (float(target[0]), float(target[1]))

    if phase == "grind":
        if float(state.get("rest_dur") or 0.0) <= 0.0:
            dur = _jitter_duration(grind_s, jitter_pct)
            state["rest_dur"] = dur
            state["rest_since"] = now
            state["rest_log_at"] = now
            state["rest_jumped"] = False
            state["rest_seq"] = None
            state["rest_returning"] = False
            state["rest_pause_at"] = 0.0
            _release_rest_jump(state, "挂机阶段")
            log(f"[休息] 阶段=挂机 本次随机={dur:.0f}s"
                f"（基准 {grind_s:.0f}s ±{jitter_pct * 100:.0f}%）")
            if target is None and not state.get("rest_warned"):
                state["rest_warned"] = True
                log("[休息] 休息点未设置：保持纯挂机"
                    "（请在界面「放大选休息点…」设置坐标）")
            elif target is not None:
                state["rest_warned"] = False
        remaining = float(state["rest_dur"]) - (
            now - float(state.get("rest_since") or now))
        if now - float(state.get("rest_log_at") or 0.0) >= _REST_LOG_INTERVAL_S:
            state["rest_log_at"] = now
            log(f"[休息] 阶段=挂机 剩余 {max(0.0, remaining):.0f}s")
        if remaining > 0.0:
            return False
        if target is None:
            state["rest_dur"] = 0.0     # 没有休息点：下帧重新随机挂机时长
            return False
        _release_inputs(state, "挂机时间到，前往休息点")
        state["rest_phase"] = "going"
        state["rest_jumped"] = False
        state["rest_since"] = now
        state["rest_log_at"] = now
        state["rest_seq"] = None
        state["rest_wait_after_jump"] = False
        state["rest_stuck_t0"] = None
        state["rest_stuck_n"] = 0
        state["rest_detour_until"] = 0.0
        state["rest_returning"] = False
        state["rest_pause_at"] = 0.0
        state["rest_move_phase"] = "接近"
        state["plat_seq"] = None
        state["plat_wait_after_jump"] = False
        _reset_jump_state(state, "休息前往")
        log(f"[休息] 阶段=前往休息点/接近 目标=({target[0]:.0f},{target[1]:.0f}) "
            f"半径 {radius_px:.1f}px，水平进入 {jump_start_px:.0f}px 后才跳跃"
            "（小地图像素）")
        return True

    if phase == "going":
        if mm is None or mm.me is None:
            _release_inputs(state, "前往休息点：小地图看不到角色")
            if now - float(state.get("rest_log_at") or 0.0) >= _REST_LOG_INTERVAL_S:
                state["rest_log_at"] = now
                log("[休息] 阶段=前往休息点：小地图看不到角色，等待"
                    + _mm_diag_text(mm))
            return True
        if target is None:
            log("[休息] 前往休息点失败：休息点坐标无效，回到挂机")
            _release_inputs(state, "休息点坐标无效")
            state["rest_phase"] = "grind"
            state["rest_dur"] = 0.0
            return False
        if state.get("jc_suppress"):
            _release_inputs(state, "jc 抑制")
            return True
        # 前往途中按需要持续跳跃，X/Y 两个方向一起修正
        in_range, dx, dy = _rest_travel(
            state, mm, target[0], target[1], radius_px, now)
        if in_range:
            _release_inputs(state, "到达休息点，松开跳跃键")
            key = _rest_jump_key()
            state["rest_jumped"] = True
            state["rest_returning"] = False
            state["rest_pause_at"] = 0.0
            log(f"[休息] 到达休息点 目标=({target[0]:.0f},{target[1]:.0f}) "
                f"dx={dx:+.1f} dy={dy:+.1f} 在范围内=是（半径 {radius_px:.1f}px），"
                f"已松开跳跃键 {key.upper()}，开始休息")
            dur = _jitter_duration(rest_s, jitter_pct)
            state["rest_phase"] = "resting"
            state["rest_since"] = time.monotonic()
            state["rest_dur"] = dur
            state["rest_log_at"] = time.monotonic()
            log(f"[休息] 阶段=休息中 本次随机={dur:.0f}s"
                f"（基准 {rest_s:.0f}s ±{jitter_pct * 100:.0f}%）")
            return True
        if now - float(state.get("rest_log_at") or 0.0) >= _REST_LOG_INTERVAL_S:
            state["rest_log_at"] = now
            log(f"[休息] 阶段=前往休息点/{state.get('rest_move_phase') or '接近'} "
                f"目标=({target[0]:.0f},{target[1]:.0f}) "
                f"dx={dx:+.1f} dy={dy:+.1f} 在范围内=否（半径 {radius_px:.1f}px），"
                f"按住={state.get('plat_dir') or '无'}")
        return True

    # resting：先确认仍在休息点范围内；离开则自动回位（倒计时暂停）
    offs = _rest_offsets(mm, target)
    in_range_txt = "未知"
    if offs is not None:
        dx, dy = offs
        if dx * dx + dy * dy > radius_px * radius_px:
            in_range_txt = "否"
            if not state.get("rest_returning"):
                state["rest_returning"] = True
                state["rest_pause_at"] = now
                log(f"[休息] 离开休息点范围 目标=({target[0]:.0f},{target[1]:.0f}) "
                    f"dx={dx:+.1f} dy={dy:+.1f} 在范围内=否"
                    f"（半径 {radius_px:.1f}px） → 回位（先接近，"
                    f"{jump_start_px:.0f}px 内再跳跃），倒计时暂停")
            _rest_travel(state, mm, target[0], target[1], radius_px, now)
            if now - float(state.get("rest_log_at") or 0.0) >= _REST_LOG_INTERVAL_S:
                state["rest_log_at"] = now
                log(f"[休息] 回位/{state.get('rest_move_phase') or '接近'} "
                    f"目标=({target[0]:.0f},{target[1]:.0f}) "
                    f"dx={dx:+.1f} dy={dy:+.1f} 在范围内=否"
                    f"（半径 {radius_px:.1f}px），按住={state.get('plat_dir') or '无'}")
            return True
        in_range_txt = "是"
        if state.get("rest_returning"):
            pause = now - float(state.get("rest_pause_at") or now)
            state["rest_since"] = float(state.get("rest_since") or now) + pause
            state["rest_returning"] = False
            state["rest_pause_at"] = 0.0
            _release_inputs(state, "已回到休息点范围")
            log(f"[休息] 回到范围 dx={dx:+.1f} dy={dy:+.1f} "
                f"在范围内=是（半径 {radius_px:.1f}px），继续倒计时")
    else:
        # 看不到角色：无法回位，释放按键但继续倒计时
        _release_inputs(state, "休息中：小地图看不到角色")
    _release_rest_jump(state, "休息中")
    remaining = float(state.get("rest_dur") or 0.0) - (
        now - float(state.get("rest_since") or now))
    if now - float(state.get("rest_log_at") or 0.0) >= _REST_LOG_INTERVAL_S:
        state["rest_log_at"] = now
        log(f"[休息] 阶段=休息中 剩余 {max(0.0, remaining):.0f}s "
            f"在范围内={in_range_txt}（半径 {radius_px:.1f}px）")
    if remaining > 0.0:
        return True
    state["rest_phase"] = "grind"
    state["rest_dur"] = 0.0
    state["rest_since"] = now
    state["rest_log_at"] = 0.0
    state["rest_jumped"] = False
    state["rest_seq"] = None
    state["rest_returning"] = False
    state["rest_pause_at"] = 0.0
    state["plat_seq"] = None
    log("[休息] 休息结束 → 回到挂机")
    return False


def _box_center(b):
    return ((float(b[0]) + float(b[2])) / 2.0,
            (float(b[1]) + float(b[3])) / 2.0)


def _box_iou(a, b) -> float:
    if not a or not b:
        return 0.0
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    aa = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    bb = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = aa + bb - inter
    return inter / union if union > 0 else 0.0


def _same_monster(box, mb, max_center_px: float = 120.0) -> bool:
    """两个框是否是同一只怪：IoU 足够或中心足够近（无稳定 ID 时的近似跟踪）。

    阈值放宽到 120px：5FPS 下快速移动的怪在两帧间位移可能较大，太紧会误判成
    “换目标”从而反复按方向键；IoU 与中心距离任一命中即认为是同一只。
    """
    if box is None or mb is None:
        return False
    if _box_iou(box, mb) >= 0.25:
        return True
    ax, ay = _box_center(box)
    bx, by = _box_center(mb)
    return math.hypot(ax - bx, ay - by) <= max_center_px


def _find_locked_monster(snap, box, rbox, band_margin=None, state=None, track_id=None):
    """在当前新鲜轨迹里找锁定怪；要求仍在 realme 攻击范围内。

    band_margin=None：按配置启用范围缓冲带（四周内缩 attack_keep_margin_px）；
    band_margin=0：强制用完整 ATTACK_RANGE（用于区分“小框超界”与“真的消失”）。
    攻击执行层与 probe 共用 MOT，短暂漏检不会再被原始空帧误判成目标消失。
    """
    if snap is None or box is None:
        return None
    rng = ATTACK_RANGE
    margin = band_margin
    if margin is None and CONFIG.get("attack_band_enabled", False):
        margin = max(0.0, float(CONFIG.get("attack_keep_margin_px", 30)))
    if margin:
        rng = {side: max(0.0, float(ATTACK_RANGE.get(side, 0)) - float(margin))
               for side in ("up", "down", "left", "right")}
    zone = _expand_box(rbox, rng) if rbox is not None else None
    best, best_d = None, None
    monsters = (_tracked_monsters(snap, state) if state is not None
                else _outer_class_dets(snap, MONSTER))
    for m in monsters:
        try:
            mb = tuple(float(v) for v in m.screen_xyxy)
        except (TypeError, ValueError):
            continue
        same_track = (track_id is not None
                      and getattr(m, "track_id", None) == track_id)
        if not same_track and not _same_monster(box, mb):
            continue
        if zone is not None:
            cx, cy = _box_center(mb)
            if not (zone[0] <= cx <= zone[2] and zone[1] <= cy <= zone[3]):
                continue
        d = _dist(_box_center(mb), _box_center(box))
        if best_d is None or d < best_d:
            best_d, best = d, mb
    return best


def _tap_dir_once(state, key: str, hold_ms: float | None = None,
                  max_hold_ms: float | None = None) -> float:
    """锁定目标时只按一次方向键（拟人化随机按住），锁定期内不再重复按。

    保护：反方向键还按着时先松开——_tap_dir_once 自己不释放反方向键，
    若残留 right 再点 left，游戏里会左右同时按住、角色原地抽搐。
    """
    min_s = (float(CONFIG.get("human_min_press_ms", 60)) / 1000.0
             if CONFIG.get("human_enabled", True) else 0.0)
    if hold_ms is None:
        ms = max(_tap_hold_ms(), min_s * 1000.0)
    else:
        ms = _human_hold_s(
            float(hold_ms) / 1000.0, min_s=min_s,
            max_s=None if max_hold_ms is None else float(max_hold_ms) / 1000.0,
        ) * 1000.0
    opposite = "right" if key == "left" else ("left" if key == "right" else None)
    if opposite:
        def _release_reverse():
            if (state.get("dir_held") == opposite
                    or state.get("plat_dir") == opposite):
                _release_dir(state, "点按反方向前先收脚")
            if opposite in (state.get("dl_dirs") or ()):
                _dl_dir_up(state, opposite)

        reverse_held = bool(
            state.get("dir_held") == opposite
            or state.get("plat_dir") == opposite
            or opposite in (state.get("dl_dirs") or ()))
        if CONFIG.get("human_enabled", True):
            _human_turn_transition(
                state, key, old_key=opposite if reverse_held else "",
                release=_release_reverse)
        else:
            _release_reverse()
    try:
        kb.down(key)
        sleep(ms / 1000.0)
        kb.up(key)
        state["dir_tap"] = key
        # 方向点按后角色已转向该侧：先记下朝向，下一帧模型后缀会再校正。
        state["realme_facing"] = key
        state["realme_facing_at"] = time.monotonic()
        state["facing_cmd_at"] = time.monotonic()
    except Exception as exc:
        log(f"按方向键 {key.upper()} 失败（忽略）：{exc}")
    return ms


def _get_attack_cadence(state):
    """P2-H8: 获取/延迟初始化 AttackCadence 技能后摇门控（attack_cast_lock_ms=0 时关闭）。"""
    lock_ms = float(CONFIG.get("attack_cast_lock_ms", 180.0) or 0.0)
    if lock_ms <= 0.0:
        return None
    cad = state.get("attack_cadence")
    tier = max(0.1, float(CONFIG.get("attack_speed_tier", 1.0) or 1.0))
    delay_s = lock_ms / 1000.0
    if cad is None:
        try:
            from fullmap_combat import AttackCadence
            cad = AttackCadence(attack_delay_sec=delay_s, speed_tier=tier,
                                min_cooldown_s=min(0.10, delay_s))
            state["attack_cadence"] = cad
        except Exception:
            return None
    else:
        cad.attack_delay_sec = delay_s
        cad.speed_tier = tier
    return cad


def _attack_key_hold(state) -> None:
    """按住当前打怪模式对应的攻击键（只 down 一次）。

    群体攻击：范围内 ≥2 只 monster 用群体攻击键；只有 1 只时用普通攻击键。
    按键需要切换时先松开旧键再按新键，避免两个键同时按住。
    """
    if state.get("jc_suppress"):
        return
    # 拟人化：攻击间隙偶尔“歇口气”（默认每 12~35s 抽一次，50% 概率停 0.15~0.45s）
    if CONFIG["human_enabled"] and CONFIG.get("human_attack_break_enabled", True):
        _bnow = time.monotonic()
        if _bnow < float(state.get("atk_break_until") or 0.0):
            _z_release(state, "拟人化：攻击间隙休息")
            return
        _bnxt = state.get("atk_break_at")
        if _bnxt is None:
            state["atk_break_at"] = _bnow + _rand_ms(
                CONFIG.get("human_attack_break_interval_s", (12.0, 35.0)))
        elif _bnow >= float(_bnxt):
            if random.random() < float(CONFIG.get("human_attack_break_prob", 0.5)):
                _bd = _rand_ms(CONFIG.get("human_attack_break_s", (0.15, 0.45)))
                state["atk_break_until"] = _bnow + _bd
                state["atk_break_at"] = _bnow + _bd + _rand_ms(
                    CONFIG.get("human_attack_break_interval_s", (12.0, 35.0)))
                _z_release(state, f"拟人化：攻击休息 {_bd:.2f}s")
                return
            state["atk_break_at"] = _bnow + _rand_ms(
                CONFIG.get("human_attack_break_interval_s", (12.0, 35.0)))
    _lock_attack_facing(state)
    state["last_attack_at"] = time.monotonic()
    if state.get("attack_stall_alerted"):
        state["attack_stall_alerted"] = False
        log("[看门狗] 攻击已恢复")
    key = _attack_key_for_state(state)
    held = state.get("atk_key_held") if state.get("z_held") else None
    if state.get("z_held") and held == key:
        # 继续按住：取消之前排队的延迟松手（目标又回来了就接着打）
        state.pop("z_release_due", None)
        state.pop("z_release_reason", None)
        return
    if state.get("z_held") and held:
        try:
            kb.up(held)
            _diag(f"切换攻击键：松开 {held.upper()}")
        except Exception as exc:
            log(f"松开 {held.upper()} 失败（忽略）：{exc}")
        state["z_held"] = False
        state["atk_key_held"] = None
        # 换键手部空隙：不是同一帧抬旧键按新键
        if CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True):
            gap = _rand_lognorm_s(0.045, 0.45, 0.020, 0.090)
            _diag(f"[拟人化] 换攻击键枢轴 {gap*1000:.0f}ms")
            sleep(gap)
    state.pop("z_release_due", None)
    state.pop("z_release_reason", None)
    try:
        kb.down(key)
        state["z_held"] = True
        state["atk_key_held"] = key
        # P2-H8: 记录技能施放硬直起点，硬直窗口内暂缓一次性转向 tap
        _cad = _get_attack_cadence(state)
        if _cad is not None:
            _cad.mark(time.monotonic())
        extra = (f"（群体攻击，范围内 {int(state.get('attack_hit_count', 0) or 0)} 只）"
                 if key != ATTACK_KEY else "")
        _diag(f"已锁定 {MONSTER}，按住 {key.upper()} 持续攻击{extra}")
    except Exception as exc:
        state["z_held"] = False
        state["atk_key_held"] = None
        log(f"按住 {key.upper()} 失败（忽略）：{exc}")


def _predict_attack_point(lock, mb, seq, now):
    """锁定目标的速度预测：hist 只在新的 snap.seq 追加，用首尾估速。

    返回 (px, py, vx, vy)；关闭预测或历史不足时返回当前中心、速度 0。
    """
    cx, cy = _box_center(mb)
    if not CONFIG.get("attack_predict_enabled", True):
        lock["hist"] = []
        return cx, cy, 0.0, 0.0
    frames = max(1, int(CONFIG.get("attack_predict_frames", 3)))
    hist = lock.get("hist")
    if not isinstance(hist, list):
        hist = []
        lock["hist"] = hist
    if not hist or hist[-1][0] != seq:
        hist.append((seq, now, cx, cy))
        while len(hist) > frames:
            hist.pop(0)
    else:
        hist[-1] = (seq, now, cx, cy)
    vx = vy = 0.0
    if len(hist) >= 2:
        t0, x0, y0 = hist[0][1], hist[0][2], hist[0][3]
        t1, x1, y1 = hist[-1][1], hist[-1][2], hist[-1][3]
        dt = t1 - t0
        if dt > 0:
            vx = max(-600.0, min(600.0, (x1 - x0) / dt))
            vy = max(-600.0, min(600.0, (y1 - y0) / dt))
    # 提前量每次锁定只抽一次：不是永远精确的 0.12s，也不是永远完美预判
    if "lead_s" not in lock:
        raw = CONFIG.get("attack_predict_lead_s", (0.06, 0.16))
        if isinstance(raw, (tuple, list)):
            lock["lead_s"] = 0.0 if random.random() < 0.15 else _rand_ms(raw)
        else:
            lock["lead_s"] = max(0.0, float(raw))
    lead = max(0.0, min(0.30, float(lock.get("lead_s") or 0.0)))
    return cx + vx * lead, cy + vy * lead, vx, vy


def _log_keep_lock(state, near_pct, margin) -> None:
    """锁定迟滞的限频日志：每 2 秒最多一条。"""
    now = time.monotonic()
    if now - float(state.get("atk_keep_log_at", 0.0)) < 2.0:
        return
    state["atk_keep_log_at"] = now
    _diag(f"[攻击] 保持锁定（新目标仅近 {near_pct:.0f}%，"
        f"阈值 {margin * 100:.0f}%）")


def _attack_skirmish_retreat(state, mbox, rbox) -> bool:
    """02 §6.2 远程贴脸拉扯；默认关闭，P8 会再给后退方向叠加悬崖护栏。"""
    if not CONFIG.get("attack_skirmish_enabled", False) or mbox is None or rbox is None:
        return False
    mx, my = _box_center(mbox)
    rx, ry = _box_center(rbox)
    if _dist((mx, my), (rx, ry)) >= float(CONFIG.get("attack_skirmish_distance_px", 60.0)):
        return False
    monster_side = "left" if mx < rx else "right"
    retreat = "right" if monster_side == "left" else "left"
    state["attack_retreat"] = True
    _z_release(state, "远程游击盒：目标贴脸，后退一步再攻击")
    _tap_dir_once(state, retreat)
    return True


def _attack_cycle(state, why: str, snap, mbox, rbox) -> None:
    """锁定最近 monster → 按一次左右方向键 → 按住攻击键持续打。

    寻怪优化（均可用配置关掉退回原行为）：
    - 锁定迟滞：新目标明显更近才换目标，否则保持锁定；
    - 速度预测：按锁定目标最近几帧估速，预测点用于判左右与算纵向差；
    - 纵向判定：纵向差超阈值时不空挥，释放并跳跃走位（保持锁定）；
    - 打不到退避：同一目标攻击太久没消失 → 拉黑该位置并换目标；
    - 范围缓冲带：保持锁定时攻击范围四周内缩，防边界反复进出（默认关闭）。
    - _z_release 负责打印“何时释放、为什么”，本函数打印“锁定/换目标”。
    """
    if state.get("jc_suppress"):
        return
    # 调用方（巡逻到站定）已经等过一次时，用这个标记跳过多余的「新目标反应」；
    # 在这里统一消费，避免提前 return 的路径把标记留到下一次锁定。
    no_extra_reaction = bool(state.pop("atk_no_reaction", False))
    lock = state.get("attack_lock")
    prev_lock = lock
    switched = False
    seq = getattr(snap, "seq", None)
    now = time.monotonic()
    facing_db = max(0.0, float(CONFIG.get("attack_facing_deadband_px", 12.0)))
    if lock:
        found = _find_locked_monster(snap, lock.get("box"), rbox, state=state,
                                     track_id=lock.get("track_id"))
        if found is not None:
            rcx, rcy = _box_center(rbox) if rbox is not None else (0.0, 0.0)
            lcx, lcy = _box_center(found)
            locked_dist = _dist((lcx, lcy), (rcx, rcy))
            switch = False
            if (CONFIG.get("attack_lock_hysteresis", True)
                    and now >= float(lock.get("hold_until") or 0.0)
                    and mbox is not None and rbox is not None
                    and not _same_monster(lock.get("box"), mbox)):
                ncx, ncy = _box_center(mbox)
                new_dist = _dist((ncx, ncy), (rcx, rcy))
                margin = float(CONFIG.get("attack_switch_margin", 0.4))
                threshold = locked_dist * (1.0 - margin)
                near_pct = ((1.0 - new_dist / locked_dist) * 100.0
                            if locked_dist > 0 else 0.0)
                if new_dist < threshold:
                    switch = True
                    switched = True
                    state["atk_switch_reason"] = (
                        f"换目标→新目标近 {near_pct:.0f}%"
                        f"（阈值 {margin * 100:.0f}%）")
                    _diag(f"[攻击] 换目标→新目标近 {near_pct:.0f}%"
                        f"（阈值 {margin * 100:.0f}%）：{MONSTER} 距 {REALME} "
                        f"{locked_dist:.0f}→{new_dist:.0f}px")
                    _z_release(state, f"换目标：新目标近 {near_pct:.0f}%"
                                      f"（阈值 {margin * 100:.0f}%）")
                    # 换目标犹豫：释放旧锁后随机等一下再建
                    # 新锁，避免"秒切"像自动瞄准。
                    if CONFIG["human_enabled"]:
                        try:
                            _n_tgt = len(_outer_class_dets(snap, MONSTER, 0.30))
                        except Exception:
                            _n_tgt = 0
                        pause = _human_switch_s(CONFIG["human_attack_switch_ms"],
                                                _n_tgt)
                        _diag(f"[拟人化] 换目标犹豫 {pause*1000:.0f}ms"
                              + (f"（候选 {_n_tgt}）" if _n_tgt else ""))
                        sleep(pause)
                else:
                    _log_keep_lock(state, near_pct, margin)
            if not switch:
                if now >= float(lock.get("hold_until") or 0.0):
                    lock["hold_until"] = now + float(CONFIG.get("attack_lock_hold_s", 0.15))
                lock["box"] = found      # 跟踪锁定怪位置，避免框抖动导致误换目标
                held = now - float(lock.get("since", lock.get("t", now)))
                giveup_s = _jit_s(state, "atk_giveup",
                                  CONFIG.get("attack_giveup_s", 6.0), 6.0,
                                  seed=lock.get("since", lock.get("t")))
                if (CONFIG.get("attack_giveup_enabled", True)
                        and held >= giveup_s):
                    retreat_s = _rand_s(CONFIG.get("attack_retreat_s", 3.0), 3.0)
                    bl = state.setdefault("attack_blacklist", [])
                    bl.append((tuple(float(v) for v in found), now + retreat_s))
                    state["attack_blacklist_ver"] = int(
                        state.get("attack_blacklist_ver", 0)) + 1
                    state["atk_retreat"] = True
                    state["atk_switch_reason"] = "退避"
                    state["atk_dy"] = None
                    _diag(f"[攻击] 退避触发：同一目标 {held:.0f}s 未消失 → "
                        f"换目标/换站位（黑名单 {retreat_s:.0f}s）")
                    _z_release(state, f"同一目标攻击 {held:.0f}s 未消失，退避")
                    return           # 本帧不攻击，下一帧由 probe 重新选目标
                px, py, vx, vy = _predict_attack_point(lock, found, seq, now)
                state["atk_predict_xy"] = (px, py)
                ady = abs(py - rcy)
                state["atk_dy"] = ady
                if _attack_skirmish_retreat(state, found, rbox):
                    state["attack_lock"] = lock
                    return
                _diag(f"[攻击] 预测=({px:.0f},{py:.0f}) "
                      f"v=({vx:.0f},{vy:.0f})")
                # 用预测点判左右：方向真的翻转才补按一次（间隔右偏随机，中位约 0.42s）。
                # 目标在正前死区内时保持原朝向，避免抖动几像素就左右来回点。
                _dx_pred = px - rcx
                side = (lock.get("key") if abs(_dx_pred) <= facing_db
                        else ("left" if _dx_pred < 0 else "right"))
                tap_gap_s = float(lock.get("tap_gap_s") or _attack_tap_gap_s())
                _cad_turn = _get_attack_cadence(state)
                _cad_ready = (_cad_turn is None or _cad_turn.ready(now))
                if (CONFIG.get("attack_predict_enabled", True)
                        and _cad_ready
                        and lock.get("key") != side
                        and now - float(lock.get("tap_at", 0.0)) >= tap_gap_s):
                    old_side = lock.get("key")
                    lock["key"] = side
                    lock["tap_at"] = now
                    lock["tap_gap_s"] = _attack_tap_gap_s()
                    state["atk_key"] = side
                    _diag(f"[攻击] 方向跟随预测点：x={px:.0f} vs {REALME} "
                        f"x={rcx:.0f} → {side.upper()}")
                    facing = _known_facing(state)
                    if facing == side:
                        # realme 后缀显示角色本来就朝目标这一侧：不补方向键，
                        # 避免多余的左右点按造成画面抽动。
                        _diag(f"[拟人化] 朝向已对正 {side.upper()}，不补方向键")
                    else:
                        # P2-H8: 若当前持续按住攻击键，先松开攻击键再发转向点按，
                        # 根治连发按住状态吞转向键的问题；下一拍由 _attack_key_hold 重按并 mark()。
                        if state.get("z_held"):
                            _hk = (str(state.get("atk_key_held") or ATTACK_KEY)
                                   .strip().lower() or ATTACK_KEY)
                            try:
                                kb.up(_hk)
                            except Exception as exc:
                                log(f"换向松开 {_hk.upper()} 失败（忽略）：{exc}")
                            state["z_held"] = False
                            state["atk_key_held"] = None
                            sleep(0.02)
                        # 拟人化：攻击换向枢轴 + 可选反按（连续过渡，不等识别帧）
                        if CONFIG["human_enabled"] and old_side:
                            gap = _rand_ms(CONFIG["human_atk_turn_windup_ms"])
                            _diag(f"[拟人化] 攻击换向枢轴 {gap*1000:.0f}ms "
                                  f"（{old_side.upper()}→{side.upper()}）")
                            sleep(gap)
                            ovs = float(CONFIG.get("human_turn_overshoot_tap_ms", 0) or 0)
                            if (ovs > 0 and random.random() < float(
                                    CONFIG.get("human_turn_overshoot_prob", 0.3))):
                                try:
                                    _tap_key(old_side, f"攻击换向反按 {old_side.upper()}", ovs)
                                except Exception as exc:
                                    log(f"攻击换向反按 {old_side.upper()} 失败（忽略）：{exc}")
                        _tap_dir_once(state, side)
                        _tap_hesitation("攻击换向")
                dy_max = float(CONFIG.get("attack_dy_max_px", 45))
                # 按“框边缘纵向间隙”判断是否真的打不到：探针能命中就说明在
                # 攻击范围内，不能只因为中心差大就跳（realme 框很高，中心差
                # 经常 >45px 但其实完全打得到，之前会边打边不停跳）。
                try:
                    _rh = max(0.0, float(rbox[3]) - float(rbox[1]))
                    _mh = max(0.0, float(mbox[3]) - float(mbox[1]))
                    vgap = max(0.0, ady - (_rh + _mh) / 2.0)
                except (TypeError, ValueError, IndexError):
                    vgap = ady
                if (CONFIG.get("attack_vertical_enabled", True)
                        and vgap > max(
                            dy_max,
                            float(ATTACK_RANGE.get("up", 0.0)),
                            float(ATTACK_RANGE.get("down", 0.0)))):
                    state["atk_switch_reason"] = "纵向走位"
                    if not state.get("atk_vertical_active"):
                        # 同一段纵向偏差只在进入时释放/记一条，避免逐帧刷屏
                        state["atk_vertical_active"] = True
                        state["atk_vjump_gap_s"] = _attack_vertical_jump_gap_s()
                        _z_release(state, f"纵向间隙 {vgap:.0f}px 超过阈值，先走位")
                        state["attack_lock"] = lock     # 保持锁定，下一帧重新判定
                        _diag(f"[攻击] 纵向边缘间隙 {vgap:.0f}px>{dy_max:.0f}px → "
                            f"跳跃走位（不空挥）")
                    jump_s = float(state.get("atk_vjump_gap_s")
                                   or _attack_vertical_jump_gap_s())
                    if now - float(state.get("atk_vjump_at", 0.0)) >= jump_s:
                        state["atk_vjump_at"] = now
                        state["atk_vjump_gap_s"] = _attack_vertical_jump_gap_s()
                        _tap_jump(f"纵向间隙 {vgap:.0f}px", state)
                    return
                state["atk_vertical_active"] = False
                _attack_key_hold(state)
                return
        else:
            # 锁定怪消失，或已越出「保持小框」（范围缓冲带）
            band = CONFIG.get("attack_band_enabled", False)
            still = (_find_locked_monster(snap, lock.get("box"), rbox,
                                          band_margin=0.0, state=state,
                                          track_id=lock.get("track_id"))
                     if band else None)
            reason = ("保持小框超界" if still is not None
                      else "锁定的 monster 已消失/离开攻击范围")
            if still is not None:
                # 刚越出保持小框：给同一目标一个短冷却，避免逐帧「释放→重锁」抖动
                block_s = float(CONFIG.get("attack_band_block_s", 0.8))
                state["attack_band_block"] = {
                    "box": tuple(float(v) for v in still),
                    "until": now + block_s,
                }
            state["atk_switch_reason"] = reason
            _schedule_z_release(state, reason)
    if mbox is None or rbox is None:
        return
    blk = state.get("attack_band_block")
    if blk:
        bbox = blk.get("box")
        until = float(blk.get("until") or 0.0)
        if (now < until and bbox is not None
                and _same_monster(bbox, mbox)):
            if now - float(state.get("atk_band_log_at", 0.0)) >= 1.0:
                state["atk_band_log_at"] = now
                _diag(f"[攻击] 缓冲带冷却：同一目标刚越出保持小框，"
                    f"剩余 {until - now:.1f}s 暂不重新锁定")
            return
        state["attack_band_block"] = None
    mx, my = _box_center(mbox)
    rx, ry = _box_center(rbox)
    dx_lock = mx - rx
    key = "left" if dx_lock < 0 else "right"
    if _attack_skirmish_retreat(state, mbox, rbox):
        return
    side = "左侧" if key == "left" else "右侧"
    now = time.monotonic()
    state["attack_lock"] = {"box": tuple(float(v) for v in mbox),
                            "key": key, "t": now, "since": now,
                            "track_id": state.get("attack_probe_track_id"),
                            "hold_until": now + float(CONFIG.get("attack_lock_hold_s", 0.15)),
                            "hist": [(seq, now, mx, my)], "tap_at": now,
                            "tap_gap_s": _attack_tap_gap_s()}
    state["attack_band_block"] = None
    state["atk_key"] = key
    state["atk_count"] = int(state.get("atk_count", 0)) + 1
    state["atk_predict_xy"] = (mx, my)
    state["atk_dy"] = abs(my - ry)
    state["atk_retreat"] = False
    state["atk_vertical_active"] = False
    if prev_lock is None:
        state["atk_switch_reason"] = "锁定"
    dist = _dist((mx, my), (rx, ry))
    tag = "换目标→" if prev_lock is not None else "锁定"
    tap_ms = _tap_hold_ms()
    atk_key = _attack_key_for_state(state)
    # 目标基本在正前、刚朝该方向移动，或 realme 后缀显示角色已朝向该侧：
    # 不再补一次方向点按，直接按住攻击键，避免「停 → 点一下 → 再打」的顿挫。
    centered = abs(dx_lock) <= facing_db
    facing = _known_facing(state)
    last_key = state.get("last_dir_released")
    last_at = float(state.get("last_dir_released_at") or 0.0)
    already_facing = (not centered and last_key == key
                      and time.monotonic() - last_at <= 0.35)
    facing_ok = (not centered and facing == key)
    delay_done = 0.0          # 已经花掉的转身/点按时长，用来抵扣下面的反应停顿
    if centered or already_facing or facing_ok:
        why_tap = ("目标基本在正前" if centered
                   else ("刚朝该方向移动" if already_facing
                         else f"{REALME} 朝向已对正"))
        _diag(f"[攻击] {tag}最近 {MONSTER}：中心 x={mx:.0f} vs {REALME} 中心 x={rx:.0f}"
            f" → {side}，{why_tap}，不再补方向键，直接按住 {atk_key.upper()} "
            f"持续攻击（距 {REALME} {dist:.0f}px，框={_fmt_xyxy(mbox)}；{why}）")
    else:
        # 确实要转身：先用极短枢轴间隔做连续过渡，再点一次方向键
        if CONFIG["human_enabled"] and facing in ("left", "right"):
            gap = _rand_ms(CONFIG["human_atk_turn_windup_ms"])
            _diag(f"[拟人化] 攻击转身枢轴 {gap*1000:.0f}ms"
                  f"（{facing.upper()}→{key.upper()}）")
            sleep(gap)
            delay_done += gap
        _diag(f"[攻击] {tag}最近 {MONSTER}：中心 x={mx:.0f} vs {REALME} 中心 x={rx:.0f}"
            f" → {side}，按一次 {key.upper()}（按住 {tap_ms:.0f}ms，拟人化随机），"
            f"随后按住 {atk_key.upper()} 持续攻击"
            f"（距 {REALME} {dist:.0f}px，框={_fmt_xyxy(mbox)}；{why}）")
        _tap_dir_once(state, key, tap_ms)
        delay_done += tap_ms / 1000.0
        delay_done += _tap_hesitation(tag.strip())
    # 新锁定/换目标反应停顿：和上面的转身/点按**重叠**，只补差额，
    # 避免「点一下方向 80~150ms，再原地站 30~90ms」看起来连停两下。
    # 换目标犹豫 / 巡逻到站定已经等过一次，这里不再叠加第二段停顿。
    if CONFIG["human_enabled"] and not switched and not no_extra_reaction:
        pause = max(0.0, _human_reaction_s(CONFIG["human_attack_reaction_ms"]) - delay_done)
        if pause > 0:
            _diag(f"[拟人化] 新目标反应补 {pause*1000:.0f}ms（{tag.strip()}）")
            sleep(pause)
    _attack_key_hold(state)


def _capture_realme_memory(snap, state, mm, at_center: bool) -> None:
    """每帧记录最后一次真值 realme（含移动过程）；中心时同时刷新锚点。"""
    realmes = _outer_class_dets(
        snap, REALME, CONFIG.get("realme_attack_min_conf", 0.30))
    realmes = _realme_prior_filter(state, snap, realmes, mm)
    _update_facing_arbiter(state, realmes, getattr(snap, "seq", None))
    if not realmes:
        return
    best = max(realmes, key=lambda d: float(getattr(d, "conf", 0.0)))
    _remember_realme(state, best, mm, at_center)


def _upjump_try(state, snap, mm, settings) -> bool:
    """目标在 realme 上方且黄点 X 卡住不动时，朝目标方向 + 跳跃尝试上平台。

    返回 True 表示本帧已执行一次“方向+跳跃”，调用方应跳过本帧其余走位。
    只在目标位于寻怪范围内、明显高于 realme、攻击范围外、且角色不在绳上时生效；
    同一目标最多尝试 upjump_max_tries 次，超过后交回原有拉黑/换层逻辑。
    """
    if not bool(CONFIG.get("upjump_enabled", True)):
        return False
    if state.get("jc_suppress"):
        return False
    if (state.get("dl_climb_latched") or state.get("dl_on_rope")
            or state.get("dl_phase") in ("JUMP_SWITCH_DOWN", "DROP_DOWN")):
        return False
    if snap is None or mm is None or getattr(mm, "me", None) is None:
        return False
    try:
        me_cx = float(mm.me["cx"])
    except (TypeError, ValueError, KeyError):
        return False
    now = time.monotonic()
    # 黄点 X 停滞统计：只在新识别帧上更新
    seq = getattr(mm, "seq", None)
    if state.get("upjump_seq") != seq:
        state["upjump_seq"] = seq
        last_cx = state.get("upjump_last_cx")
        if last_cx is None or abs(me_cx - float(last_cx)) >= 1.0:
            state["upjump_last_cx"] = me_cx
            state["upjump_last_at"] = now
    thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
    truth = _outer_class_dets(snap, REALME, thr)
    if not truth:
        return False
    rbox = tuple(float(v) for v in truth[0].screen_xyxy)
    rx, ry = _box_center(rbox)
    # 寻怪范围（与 _patrol_target 同一套：中心=realme，长宽来自设置）
    half_w, half_h = _patrol_search_half(settings)
    # 选寻怪范围内、realme 上方、水平最近的怪
    best = None
    for mon in _outer_class_dets(snap, MONSTER):
        try:
            mb = tuple(float(v) for v in mon.screen_xyxy)
            mx, my = (float(v) for v in mon.screen_center)
        except (TypeError, ValueError):
            continue
        # 怪物边框必须与寻怪矩形相交，范围外的怪不参与上跳
        if (mb[2] < rx - half_w or mb[0] > rx + half_w
                or mb[3] < ry - half_h or mb[1] > ry + half_h):
            continue
        dy = ry - my
        if dy < float(CONFIG.get("upjump_dy_min_px", 60.0)):
            continue
        dx = mx - rx
        cand = (abs(dx), dx, mx, my, dy)
        if best is None or cand[0] < best[0]:
            best = cand
    if best is None:
        state["upjump_tries"] = 0
        state["upjump_target"] = None
        return False
    _adx, dx, mx, my, dy = best
    # 换目标（按 40px 网格）就重置尝试次数
    tgt = (round(mx / 40.0), round(my / 40.0))
    if state.get("upjump_target") != tgt:
        state["upjump_target"] = tgt
        state["upjump_tries"] = 0
    tries = int(state.get("upjump_tries") or 0)
    max_tries = int(CONFIG.get("upjump_max_tries", 3))
    if tries >= max_tries:
        return False
    last_at = float(state.get("upjump_last_at") or now)
    if now - last_at < _jit_s(state, "upjump_stall",
                              CONFIG.get("upjump_stall_s", 1.2), 1.2,
                              seed=state.get("upjump_last_at")):
        return False
    if now < float(state.get("upjump_cooldown_until") or 0.0):
        return False
    # 屏幕 X 同向：目标在左（dx<0）→ 按 left
    dir_key = "left" if dx < 0 else "right"
    jump_key = str(CONFIG.get("jump_key", "c"))
    try:
        # 先按住方向键走一小段，再在方向键保持按下的状态下按跳；
        # 跳起后方向键继续按住，落地后再松，避免半空松键跳不上平台。
        _press_dir(state, dir_key, "向上补跳")
        sleep(_rand_ms(CONFIG.get("upjump_dir_hold_ms", (80, 160))))
        kb.down(jump_key)
        sleep(_rand_ms(CONFIG["platform_jump_hold_ms"]))
        kb.up(jump_key)
        sleep(_rand_ms(CONFIG.get("upjump_dir_keep_ms", (220, 380))))
        _release_dir(state, "向上补跳收尾")
    except Exception:
        try:
            kb.up(jump_key)
            _release_dir(state, "向上补跳异常收尾")
        except Exception:
            pass
        return False
    state["upjump_tries"] = tries + 1
    state["upjump_last_at"] = time.monotonic()
    state["upjump_cooldown_until"] = (time.monotonic()
                                      + _rand_s(CONFIG.get("upjump_cooldown_s", 2.0), 2.0))
    log(f"[挂机] 目标在上方且黄点 X {now - last_at:.1f}s 未移动，"
        f"朝{dir_key}+跳跃接近（第 {tries + 1}/{max_tries} 次，"
        f"dx={dx:+.0f} dy={dy:+.0f}px）")
    return True


def _platform_tick(state, snap, mm, settings, patrol_delta=None,
                   allow_jump=None) -> None:
    """平台挂机（连续按住）：超出容差圈就持续走，回圈/水平到位才松键。

    patrol_delta=(dx, dy, dist) 时由「平台巡逻」传入目标相对 realme 的屏幕差值：
    移动/卡住/补跳沿用同一套水平控制器，但不刷新平台锚点；一旦 realme
    攻击范围出现 monster 就停下开打。巡逻目标由 realme 寻怪范围给出（屏幕像素），
    这里只负责接近；不能用小地图容差当巡逻的到达阈值。

    - 只在新的小地图识别帧（mm.seq 变化）上做决策，中间帧保持按键状态；
    - |dx| > enter(3px) 开始按住，按到 |dx| ≤ release(1px) 才松；
    - 方向反了不先松键站着等：交给 _press_dir 做「惯性跟随→收脚→转向」的连续过渡；
    - 松键带 5FPS 盲走提前量（speed × 0.2s），避免冲过中心；
    - 补跳前先松方向键，跳完等一帧新结果再决策（巡逻纵向差大时改为保持方向键边走边跳）；
    - 卡住按时间窗统计（1s 内位移 <1px 才算没进展），连续 2 个窗无进展就补跳；
    - 补跳后按新帧距离评估收益，连续无收益时暂停补跳/放弃巡逻目标，避免无限跳。
    """
    # 平台巡逻默认不跳（patrol_jump_enabled=False，只靠左右走接近）；
    # 平台挂机、双层挂机仍保持原有补跳。调用方也可显式传入 allow_jump。
    if allow_jump is None:
        allow_jump = (bool(CONFIG.get("patrol_jump_enabled", False))
                      or state.get("active_mode") != "platform_patrol")
    if not allow_jump and _jump_state(state).get("pending"):
        _reset_jump_state(state, "平台巡逻不需要跳跃")
        state["plat_wait_after_jump"] = False
    patrol = patrol_delta is not None
    now = time.monotonic()
    state["probe_diag"] = None          # 本帧是否真的调用了 probe，由下面重新写入
    if mm is None or mm.me is None:
        _attack_diag(state, "mm_lost")
        _release_inputs(state, "小地图里看不到角色（黄菱形）")
        state["converged"] = False
        state["plat_seq"] = None
        state["plat_stuck_t0"] = None
        _log_once_platform("mm_lost", "小地图里看不到角色（黄菱形）"
                           + _mm_diag_text(mm))
        _sleep_cancellable(state, CONFIG["platform_missing_wait"])
        return
    _PLATFORM_LOGGED.discard("mm_lost")
    target = None
    if patrol_delta is None:
        target = _platform_target(mm, settings)
        if target is None:
            _attack_diag(state, "no_center")
            _release_inputs(state, "还没有设置平台中心")
            state["plat_seq"] = None
            _log_once_platform("no_center", "还没有平台中心：在预览里点「点选平台中心」后点小地图")
            _sleep_cancellable(state, CONFIG["platform_missing_wait"])
            return
        _PLATFORM_LOGGED.discard("no_center")

    # 识别节拍停滞守卫：一直没新 seq 就不再盲走
    seq = getattr(mm, "seq", None)
    if seq is not None and state.get("mm_seq_seen") != seq:
        state["mm_seq_seen"] = seq
        state["mm_seq_at"] = now
    if (state.get("plat_dir")
            and now - float(state.get("mm_seq_at", now)) > CONFIG["platform_stale_release_s"]):
        _release_dir(state, "小地图识别节拍停滞")

    if state.get("jc_suppress"):
        _attack_diag(state, "jc_suppress", in_circle=None)
        _release_dir(state, "jc 抑制")
        _z_release(state, "jc 抑制")
        _reset_jump_state(state, "jc 抑制")
        return

    me = mm.me
    # 目标在上方且黄点 X 卡住 → 朝目标方向 + 跳跃尝试上平台
    if _upjump_try(state, snap, mm, settings):
        _release_dir(state, "上跳接近目标")
        state["plat_seq"] = None
        state["plat_stuck_t0"] = None
        state["platform_stuck"] = 0
        return
    if patrol_delta is not None:
        # 巡逻：dx/dy/dist 都是 realme→monster 的屏幕坐标差（YOLO 框中心）
        dx, dy, dist = (float(patrol_delta[0]), float(patrol_delta[1]),
                        float(patrol_delta[2]))
        # 巡逻落点低频小抖动：屏幕像素 ±2.5px，远小于攻击范围，避免走成直线
        if CONFIG["human_enabled"]:
            if now >= float(state.get("patrol_jit_until") or 0.0):
                state["patrol_jit_x"] = random.uniform(-2.5, 2.5)
                state["patrol_jit_until"] = now + random.uniform(1.0, 2.0)
            if abs(dx) > 10.0:
                dx += float(state.get("patrol_jit_x") or 0.0)
    else:
        tx, ty = target
        dx, dy = float(me["cx"]) - tx, float(me["cy"]) - ty
        dist = math.hypot(dx, dy)
        # 拟人化：平台目标落点给 ±1~2px 抖动（巡逻的 dx 是屏幕像素，不抖）
        dx = _human_move_dx(state, dx, now)
    tol = float(settings.get("tolerance_px", CONFIG["tolerance_px"]) or 0.0)
    tol = max(0.0, tol)
    # 平台挂机的 dist 是小地图像素，直接和容错比；
    # 平台巡逻的 dist 是 realme→monster 的屏幕像素，不能用小地图容差当阈值，
    # 只在小到 1px 噪声范围内才停（正常情况下由攻击范围判定抢先结束）。
    arrive_px = 1.0 if patrol else max(tol, 1.0)
    # 真值 realme 出现就记录（走位过程也记）；只有平台挂机中心才刷新锚点，
    # 巡逻走到怪物附近不能把平台锚点搬过去。
    _capture_realme_memory(snap, state, mm,
                           (not patrol) and dist <= max(tol, 1.0))

    # 平台巡逻：当前攻击范围里已经有 monster* → 立即停止走位、按现有攻击逻辑开打；
    # 不要求先回到平台中心，否则会从怪物身边走回去。
    if patrol:
        has = False
        why = "没有识别结果"
        if snap is not None:
            has, why, mbox, rbox, _detail = _attack_probe(
                snap, state, mm, False)
        group_hold = (state.get("active_mode") in
                      ("platform_patrol", "dual_layer", "multi_layer")
                      and state.get("patrol_group_move"))
        if has and not state.get("jc_suppress") and not group_hold:
            _attack_diag(state, "patrol_has",
                         in_circle=_me_in_platform_circle(mm, settings))
            _release_dir(state, "巡逻进入攻击范围")
            state["plat_seq"] = None
            state["plat_stuck_t0"] = None
            state["platform_stuck"] = 0
            just_arrived = not bool(state.get("converged"))
            state["converged"] = True
            # 巡逻→攻击站定：只在刚到位那一次停，攻击期间不重复停
            if just_arrived and CONFIG["human_enabled"]:
                pause = _rand_ms(CONFIG["human_attack_stand_ms"])
                _diag(f"[拟人化] 巡逻到站定 {pause*1000:.0f}ms 再开打")
                sleep(pause)
                state["atk_no_reaction"] = True
            _attack_cycle(state, why, snap, mbox, rbox)
            return
        _attack_diag(state, "patrol_has_but_suppressed" if has else "patrol_no_hit",
                     in_circle=_me_in_platform_circle(mm, settings))
        _schedule_z_release(state, "巡逻目标不在攻击范围，继续接近")

    # 追怪安全边界（仅巡逻）：角色(小地图)贴到容差圈边缘就不再往外追，
    # 防止一路追出平台掉下去（平台小、掉下去跳不回来，宁可打不到也不越界）。
    # 配置了安全区时，边界由安全区负责（_dual_layer_tick 的余量门控 + 主循环全局门控）。
    # 平台中心是老「平台挂机」配置，可能早已偏离实际活动区（实测 center x≈149，
    # 而安全区只有 27~78）：角色永远在中心左边，于是“远离中心”的整侧追击（往左）
    # 会被全部挡掉，表现就是绳子左边的怪从不去找。
    _sz_for_chase = settings.get("safe_zones") if isinstance(settings, dict) else None
    # 注意：这条“平台中心 + 容错半径”的追击边界只适用于「平台巡逻」——
    # 它的平台通常很小，掉下去跳不回来。双层/多层挂机传进来的 patrol_delta
    # 只是“朝怪走”，此时再用平台中心当边界会把角色困在中心附近（平台中心
    # 往往早就偏离实际活动区），表现就是“有怪不走、原地被堵”。
    if (patrol and not _sz_for_chase
            and state.get("active_mode") == "platform_patrol"):
        _pc = _platform_target(mm, settings)
        if _pc is not None:
            _me_dx = float(me["cx"]) - _pc[0]
            _me_dist = math.hypot(_me_dx, float(me["cy"]) - _pc[1])
            _chase_limit = max(1.0, tol - float(CONFIG.get("patrol_chase_margin_px", 2.0)))
            # 追击方向远离中心（屏幕与小地图 X 同向：巡逻 dx 与 me_dx 异号 = 往外追）
            if _me_dist >= _chase_limit and dx * _me_dx < 0:
                _release_dir(state, "追怪到安全边界，停下防止掉出平台")
                _z_release(state, "边界外目标不强追")
                state["plat_stuck_t0"] = None
                state["platform_stuck"] = 0
                _diag(f"追怪到边界：me={_me_dist:.1f}px ≥ 限{_chase_limit:.1f}px，停下")
                return

    if dist <= arrive_px:
        if patrol:
            # 已到怪物标记附近但 YOLO 仍没给出攻击框：停住等下一帧，不左右乱走
            _attack_diag(state, "patrol_near_no_monster", in_circle=True,
                         dist=dist)
            _release_dir(state, "已到巡逻目标附近")
            state["plat_seq"] = None
            state["plat_stuck_t0"] = None
            state["platform_stuck"] = 0
            state["converged"] = True
            _schedule_z_release(state, "巡逻目标附近没有 monster*")
            return
        # 已在容错圈内：停止移动；有怪就按住攻击，没有就待机
        _release_dir(state, "已回到平台容差圈")
        state["plat_seq"] = None
        state["plat_stuck_t0"] = None
        state["platform_stuck"] = 0
        state["converged"] = True
        has = False
        why = "没有识别结果"
        if snap is not None:
            has, why, mbox, rbox, _detail = _attack_probe(
                snap, state, mm, bool(state.get("converged")))
        if has and not state.get("jc_suppress"):
            _attack_diag(state, "center_has", in_circle=True, dist=dist)
            _attack_cycle(state, why, snap, mbox, rbox)
        else:
            _attack_diag(state, "center_has_but_suppressed" if has else "center_idle",
                         in_circle=True, dist=dist)
            if not has:
                _schedule_z_release(state, "平台中心范围内没有 monster*")
            else:
                _z_release(state, "jc 抑制")
            if allow_jump:
                _maybe_center_vertical_jump(state, snap, mm, now)
            _idle_micro(state, dx)
        return

    _schedule_z_release(state, "巡逻目标不在攻击范围，继续移动" if patrol
                        else "离开平台中心，先移动")
    state["converged"] = False

    # 补跳后等一帧新识别结果，避免用旧位置立刻继续按
    if state.get("plat_wait_after_jump"):
        if seq is None or seq == state.get("plat_jump_seq"):
            _attack_diag(state, "jump_wait", in_circle=False, dist=dist)
            return
        state["plat_wait_after_jump"] = False
        _eval_platform_jump(state, dist, seq, patrol=patrol)
        # 巡逻补跳无收益会直接放弃目标，本帧不要再朝旧目标走
        if (patrol and CONFIG.get("patrol_lock_enabled", True)
                and state.get("patrol_lock") is None):
            _attack_diag(state, "jump_abandoned", in_circle=False, dist=dist)
            return

    # 同一识别帧只维持按键状态，不重复决策
    if seq is not None and seq == state.get("plat_seq"):
        _attack_diag(state, "seq_wait", in_circle=False, dist=dist)
        return
    if seq is not None:
        state["plat_seq"] = seq
    _attack_diag(state, "move", in_circle=False, dist=dist)
    # 拟人化：途中“看一眼”的小停顿（只松键，不反向）
    if (CONFIG["human_enabled"]
            and now < float(state.get("human_move_pause_until") or 0.0)):
        _release_dir(state, "拟人化：途中小停")
        return

    # 速度在线估计：按住期间用相邻识别帧的位移（像素/秒）
    held = state.get("plat_dir")
    last = state.get("plat_me")
    last_t = float(state.get("plat_me_at") or 0.0)
    if (held and last and CONFIG["speed_adapt"] and now - last_t > 0.05):
        moved = ((last[0] - float(me["cx"])) if held == "left"
                 else (float(me["cx"]) - last[0]))
        if moved > 0.15:
            meas = moved / (now - last_t)
            prev = float(state.get("speed_est") or CONFIG["speed_px_per_sec"])
            alpha = float(CONFIG["speed_alpha"])
            state["speed_est"] = _clamp(
                alpha * meas + (1.0 - alpha) * prev, 3.0, 20.0)
    state["plat_me"] = (float(me["cx"]), float(me["cy"]))
    state["plat_me_at"] = now

    speed = float(state.get("speed_est") or CONFIG["speed_px_per_sec"])
    blind = max(0.0, speed * float(CONFIG["platform_blind_s"]))
    enter_px = float(CONFIG["platform_hold_enter_px"])
    release_px = float(CONFIG["platform_hold_release_px"])
    # 停键带：至少回到死区(2px)内；速度越高盲走越多，按 blind 提前
    release_band = max(release_px, float(CONFIG["platform_deadband_px"]), blind)
    start_dir = ("left" if dx > 0 else "right") if abs(dx) > enter_px else None

    # 近中心点动（仅回平台中心）：连续按住 + 换向延迟 + 惯性会冲过中心形成 ±8~10px
    # 振荡，把角色甩出平台。改为单步点动，单步位移钳到「不超过剩余误差90%」，
    # 保证每步都更靠近中心、永不过冲，单调逼近直到停进死区。远中心仍按住快走。
    if (not patrol and CONFIG.get("platform_tap_enabled", False)
            and start_dir is not None):
        _tap_zone = max(float(CONFIG.get("platform_tap_zone_px", 10.0)), 2.0 * tol)
        if abs(dx) <= _tap_zone:
            if (state.get("dir_held") == start_dir
                    or state.get("plat_dir") == start_dir):
                _release_dir(state, "近中心改点动")
            state["plat_stuck_t0"] = None
            state["platform_stuck"] = 0
            if abs(dx) > release_px:
                _spd = _clamp(speed, 5.0, 120.0)
                _ms = min(float(CONFIG.get("platform_tap_max_ms", 80.0)),
                          abs(dx) * 0.9 / _spd * 1000.0)
                _ms = max(_ms, float(CONFIG["human_min_press_ms"]))
                _tap_dir_once(state, start_dir, hold_ms=_ms, max_hold_ms=_ms)
                state["dir_held"] = None
                state["plat_dir"] = None
            return

    # 已按住：误差进停键带 → 松开；方向反了 → 交给 _press_dir 连续转身，
    # 不在原地松键等识别节拍。
    if held is not None:
        same_dir = ((dx > 0 and held == "left") or (dx < 0 and held == "right"))
        # 拟人化：走到约一半路程时，15% 概率停 60~140ms 再继续
        _start_err = float(state.get("human_move_start_err") or 0.0)
        if (CONFIG["human_enabled"] and _start_err >= 8.0
                and not state.get("human_move_micro_done")
                and abs(dx) <= _start_err * 0.5):
            state["human_move_micro_done"] = True
            if random.random() < float(CONFIG.get("human_move_microfix_prob", 0.15)):
                _release_dir(state, "拟人化：途中看一眼")
                state["human_move_pause_until"] = now + _rand_ms(
                    CONFIG.get("human_move_microfix_ms", (60, 140)))
                return
        if abs(dx) <= release_band or (not same_dir and start_dir is None):
            _release_dir(state, "水平到位" if same_dir else "回到死区")
            held = None
        elif not same_dir:
            held = None
    if held is None and start_dir is not None:
        # 拟人化：新目标先“看到”再动，起步延迟 80~240ms
        if CONFIG["human_enabled"]:
            arm = state.get("human_move_arm_at")
            if arm is None:
                state["human_move_arm_at"] = now + _rand_ms(
                    CONFIG.get("human_move_start_ms", (80, 240)))
                state["human_move_micro_done"] = None
                return
            if now < float(arm):
                return
            state["human_move_arm_at"] = None
        _press_dir(state, start_dir,
                   f"距{'巡逻目标' if patrol else '中心'} {dist:.0f}px，误差 {dx:+.1f}px")
        held = start_dir
        state["human_move_start_err"] = abs(dx)

    # 巡逻斜向接近：纵向偏差大时保持方向键边走边跳（不参与收益评估）
    jst = _jump_state(state)
    try:
        diag_dy = float(CONFIG.get("patrol_jump_hold_dir_dy_px", 0.0) or 0.0)
    except (TypeError, ValueError):
        diag_dy = 0.0
    if (allow_jump and patrol and held and not jst.get("pending")
            and diag_dy > 0.0 and abs(dy) > diag_dy
            and now >= float(state.get("patrol_move_jump_next", 0.0))):
        state["patrol_move_jump_next"] = now + _rand_s(
            CONFIG["patrol_move_jump_cooldown_s"])
        _do_platform_jump(state, dist, dy, seq,
                          f"巡逻纵向差 {dy:+.0f}px，边走边跳",
                          patrol=True, keep_dir=True)

    # 卡住：按住期间每 1s 比较一次，窗内位移 <1px 记一次没进展
    if held:
        me_xy = (float(me["cx"]), float(me["cy"]))
        if state.get("plat_stuck_t0") is None:
            state["plat_stuck_t0"] = now
            state["plat_stuck_dist"] = dist
            state["plat_stuck_me"] = me_xy
        elif now - float(state["plat_stuck_t0"]) >= CONFIG["platform_stuck_window_s"]:
            progressed = float(state.get("plat_stuck_dist", dist)) - dist
            if CONFIG.get("platform_stuck_use_displacement", True):
                # 按真实位移判卡住：过冲振荡时角色在动，只是没靠近目标，
                # 用距离缩短量会误判为卡住而频繁补跳。
                sx, sy = state.get("plat_stuck_me") or me_xy
                no_progress = math.hypot(me_xy[0] - sx, me_xy[1] - sy) < 1.0
            else:
                no_progress = progressed < 1.0
            if no_progress:
                state["platform_stuck"] = int(state.get("platform_stuck", 0)) + 1
            else:
                state["platform_stuck"] = 0
            state["plat_stuck_t0"] = now
            state["plat_stuck_dist"] = dist
            state["plat_stuck_me"] = me_xy
            if state["platform_stuck"] >= CONFIG["platform_stuck_attempts"]:
                state["platform_stuck"] = 0
                state["plat_stuck_t0"] = None
                if allow_jump:
                    keep_dir = bool(patrol and diag_dy > 0.0 and abs(dy) > diag_dy)
                    jumped = _do_platform_jump(
                        state, dist, dy, seq, "连续移动没有进展",
                        patrol=patrol, keep_dir=keep_dir)
                    if jumped and not keep_dir:
                        held = None
    else:
        state["plat_stuck_t0"] = None
        state["platform_stuck"] = 0
        # 水平已在死区但垂直偏差仍在：松键状态下补跳
        try:
            need_dy = float(CONFIG.get(
                "patrol_jump_hold_dir_dy_px" if patrol
                else "platform_center_jump_dy_px", 0.0) or 0.0)
        except (TypeError, ValueError):
            need_dy = 0.0
        if (allow_jump and abs(dx) <= enter_px and abs(dy) > need_dy
                and now >= float(state.get("platform_next_jump", 0.0))):
            state["platform_next_jump"] = now + _rand_s(
                CONFIG["platform_jump_cooldown_s"])
            _do_platform_jump(state, dist, dy, seq,
                              f"水平已对齐但纵向偏差 {dy:+.0f}px",
                              patrol=patrol)

    _diag(f"{'平台巡逻' if patrol else '平台挂机(连续)'}："
          f"距{'巡逻目标' if patrol else '中心'} {dist:.0f}px，"
          f"误差 {dx:+.1f},{dy:+.1f}px，"
          f"按住={held or '无'}，速度估计 {speed:.1f}px/s")


def _patrol_search_half(settings):
    """平台巡逻寻怪长方形的半长/半宽（屏幕像素）：(水平总宽/2, 垂直总高/2)。"""
    def _val(key):
        return max(0.0, float(settings.get(key, CONFIG[key]) or 0.0))
    return _val("patrol_range_w_px") / 2.0, _val("patrol_range_h_px") / 2.0


def _patrol_frame_key(snap):
    """识别帧唯一键：宿主可能有多路发布者，seq 会撞号，必须带上 ts。"""
    return (getattr(snap, "seq", None), getattr(snap, "ts", None))


def _patrol_boxes_match(a, b) -> bool:
    """两个 monster 框是否算同一只：IoU 或中心距离（阈值随框尺寸自适应）。"""
    if not a or not b:
        return False
    if _box_iou(a, b) >= 0.25:
        return True
    try:
        aw = max(float(a[2]) - float(a[0]), float(a[3]) - float(a[1]))
    except (TypeError, ValueError, IndexError):
        aw = 0.0
    try:
        ratio = float(CONFIG.get("patrol_lock_match_ratio", 0.9))
        floor = float(CONFIG.get("patrol_lock_match_min_px", 40.0))
    except (TypeError, ValueError):
        ratio, floor = 0.9, 40.0
    thr = max(1.0, max(floor, ratio * aw))
    return _dist(_box_center(a), _box_center(b)) <= thr


def _prune_patrol_skip(state) -> None:
    lst = state.get("patrol_skip") or []
    if not lst:
        return
    now = time.monotonic()
    live = [(box, until) for box, until in lst if float(until) > now]
    if len(live) != len(lst):
        state["patrol_skip"] = live


def _patrol_skip_hit(state, box) -> bool:
    """补跳放弃黑名单：中心/框接近就跳过该目标。"""
    for bl_box, _until in state.get("patrol_skip") or []:
        if _patrol_boxes_match(bl_box, box):
            return True
    return False


def _patrol_skip_add(state, box, seconds) -> None:
    _prune_patrol_skip(state)
    try:
        until = time.monotonic() + max(0.0, float(seconds))
        state.setdefault("patrol_skip", []).append(
            (tuple(float(v) for v in box), until))
    except (TypeError, ValueError):
        pass


def _patrol_set_lock(state, cand, frame_key, reason: str) -> None:
    """锁定/换目标：写入锁定、同步 patrol_target，并重置走位与补跳计数。"""
    now = time.monotonic()
    state["patrol_lock"] = {
        "box": tuple(float(v) for v in cand["box"]),
        "center": tuple(float(v) for v in cand["center"]),
        "dist": float(cand["dist"]),
        "since": now,
        "lost_n": 0,
        "lost_at": None,
        "lost_logged": False,
        "frame": frame_key,
    }
    state["patrol_new"] = None
    state["patrol_target"] = tuple(float(v) for v in cand["center"])
    state["plat_stuck_t0"] = None
    state["platform_stuck"] = 0
    state["plat_seq"] = None
    state["patrol_tp_pending"] = None
    _reset_jump_state(state, "巡逻目标变化")
    cx, cy = cand["center"]
    _diag(f"[巡逻] {reason}：目标=({cx:.0f},{cy:.0f}) "
        f"距 realme {float(cand['dist']):.0f}px")


def _patrol_clear_lock(state, reason: str) -> None:
    had = state.get("patrol_lock") is not None
    state["patrol_lock"] = None
    state["patrol_new"] = None
    state["patrol_target"] = None
    state["plat_stuck_t0"] = None
    state["platform_stuck"] = 0
    state["plat_seq"] = None
    _reset_jump_state(state, reason)
    if had:
        _diag(f"[巡逻] 释放目标（{reason}）")


def _patrol_target(snap, state, mm, settings):
    """从 YOLO 检出的 monster* 里选巡逻目标（带锁定与切换迟滞）。

    寻怪范围是屏幕坐标里的长方形：中心=realme 当前框中心，
    水平总宽=patrol_range_w_px、垂直总高=patrol_range_h_px。
      - 候选过滤：怪物边框与「中心=realme 中心、宽/高=寻怪范围」的矩形相交
        （不是只看怪物中心点，避免中心偏出范围就漏怪）；
      - 过滤攻击退避黑名单、补跳放弃黑名单；
      - 有锁定时保持当前目标，只有新目标明显更近且连续多帧领先才切换；
      - 目标短暂丢帧时沿用最后位置，超过保持帧数才重新选。
    返回 ((dx, dy, dist), meta)；dx=realme.x-monster.x、dy=realme.y-monster.y，
    与平台控制器的符号一致（dx>0 表示目标在左边，按 left）；dist 为屏幕距离。
    """
    half_w, half_h = _patrol_search_half(settings)
    meta = {"half_w": half_w, "half_h": half_h,
            "w": half_w * 2.0, "h": half_h * 2.0,
            "candidates": 0, "target": None, "realme": None}
    if snap is None:
        return None, meta
    thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
    truth = _outer_class_dets(snap, REALME, thr)
    truth = _realme_prior_filter(state, snap, truth, mm)
    source, box, _reason, _used_truth = _realme_resolve(
        state, snap, truth, thr, mm, False)
    meta["truth"] = bool(_used_truth)   # 本帧是否真值检出（记忆/兜底不算）
    if box is None:
        meta["source"] = source
        return None, meta
    rx, ry = _box_center(box)
    meta["realme"] = (rx, ry)
    meta["source"] = source

    _prune_patrol_skip(state)
    raw_monsters = list(_tracked_monsters(snap, state))
    cands = []
    out_of_range = 0
    # 超范围怪物里最接近矩形的那只的偏移量（屏幕像素），诊断“到底差在水平还是垂直”
    nearest_dx = None
    nearest_dy = None
    nearest_box = None
    for monster in raw_monsters:
        try:
            mb = tuple(float(v) for v in monster.screen_xyxy)
            mx, my = (float(v) for v in monster.screen_center)
        except (TypeError, ValueError):
            continue
        # 明显打不到的纵向目标不选：同一平台只能左右走，攻击纵向上限
        # attack_dy_max_px 之外（默认留 120px 余量）的目标走过去也够不着，
        # 典型是另一层的怪；选中它会让角色贴着平台边缘来回走、始终不攻击。
        _vlim = float(CONFIG.get("patrol_vertical_reject_px", 120.0))
        if _vlim > 0:
            _vgap = (ry - mb[3]) if my < ry else (mb[1] - ry)
            if _vgap > _vlim:
                out_of_range += 1
                continue
        # 候选过滤：怪物「边框」与寻怪矩形相交即算候选，而不是只看中心点。
        # 3D 视角下怪物远近视差会让它的屏幕 Y 与玩家中心差很多，中心常常
        # 超过 ±half_h 被判成超范围——实测「检出怪物=5~15、进入范围=0」就是
        # 怪在身边却全被中心点过滤掉。改用边框相交后，只要框碰到矩形就打。
        if (mb[2] < rx - half_w or mb[0] > rx + half_w
                or mb[3] < ry - half_h or mb[1] > ry + half_h):
            out_of_range += 1
            _adx = abs(mx - rx)
            _ady = abs(my - ry)
            if nearest_dx is None or _adx < nearest_dx:
                nearest_dx = _adx
                nearest_box = mb
            if nearest_dy is None or _ady < nearest_dy:
                nearest_dy = _ady
            continue
        # 安全区只检查黄菱形（主循环全局门控已做），不在此过滤怪物
        # 因为怪物中心是屏幕像素坐标，安全区是小地图局部坐标，两者不可比
        if _attack_blacklist_hit(state, mb):
            continue
        if _patrol_skip_hit(state, mb):
            continue
        cands.append({"box": mb, "center": (mx, my),
                      "dist": math.hypot(mx - rx, my - ry),
                      "track_id": getattr(monster, "track_id", None)})
    cands.sort(key=lambda c: c["dist"])
    meta["candidates"] = len(cands)
    meta["candidate_list"] = cands
    meta["raw_monsters"] = len(raw_monsters)
    # 诊断（节流 2s，仅在没选中目标时）：区分「YOLO 没检出怪物」还是
    # 「检出了但被寻怪矩形过滤」，便于定位“有怪却切层/不打怪”。
    if not cands and time.monotonic() - float(state.get("dl_patrol_diag_at") or 0.0) >= 2.0:
        _diag(f"[双层挂机] 寻怪诊断：检出怪物={len(raw_monsters)} 进入范围={len(cands)} "
            f"超范围={out_of_range} realme中心=({rx:.0f},{ry:.0f}) "
            f"范围±{half_w:.0f}×{half_h:.0f}px 来源={source} truth={meta.get('truth')}"
            + (f"｜超范围里最近偏移 dx={nearest_dx:.0f} dy={nearest_dy:.0f}"
               f" 框=({nearest_box[0]:.0f},{nearest_box[1]:.0f},"
               f"{nearest_box[2]:.0f},{nearest_box[3]:.0f})"
               if nearest_dx is not None and nearest_box is not None else ""))
        state["dl_patrol_diag_at"] = time.monotonic()

    key = _patrol_frame_key(snap)
    new_frame = state.get("patrol_frame_key") != key
    if new_frame:
        state["patrol_frame_key"] = key

    def _delta(cand):
        cx, cy = cand["center"]
        meta["box"] = tuple(cand["box"])
        return (rx - cx, ry - cy, float(cand["dist"])), meta

    if not CONFIG.get("patrol_lock_enabled", True):
        state["patrol_lock"] = None
        if not cands:
            return None, meta
        best = cands[0]
        meta["target"] = best["center"]
        meta["dist"] = best["dist"]
        return _delta(best)

    lock = state.get("patrol_lock")
    if lock is not None and (
            _attack_blacklist_hit(state, lock.get("box"))
            or _patrol_skip_hit(state, lock.get("box"))):
        _patrol_clear_lock(state, "锁定目标已拉黑")
        lock = None
    # 锁定目标的安全区检查已删除（怪物是屏幕像素坐标，安全区是小地图局部坐标，不可比）
    # 安全区约束由主循环全局门控负责（只查黄菱形）
    if lock is None:
        if not cands:
            return None, meta
        best = cands[0]
        _patrol_set_lock(state, best, key, "锁定最近目标")
        meta["target"] = best["center"]
        meta["dist"] = best["dist"]
        return _delta(best)

    cur = None
    for cand in cands:
        if _patrol_boxes_match(lock.get("box"), cand["box"]):
            cur = cand
            break
    if cur is not None:
        lock.update({"box": cur["box"], "center": cur["center"],
                     "dist": cur["dist"], "lost_n": 0,
                     "lost_at": None, "lost_logged": False})
        state["patrol_target"] = tuple(cur["center"])
        best = cands[0]
        switched = False
        if best is not cur and cur["dist"] > 1e-6:
            try:
                margin = float(CONFIG.get("patrol_switch_margin", 0.35))
            except (TypeError, ValueError):
                margin = 0.35
            margin = max(0.0, min(0.9, margin))
            if best["dist"] < cur["dist"] * (1.0 - margin):
                nw = state.get("patrol_new")
                if new_frame:
                    if (isinstance(nw, dict)
                            and _patrol_boxes_match(nw.get("box"), best["box"])):
                        nw["run"] = int(nw.get("run", 0)) + 1
                    else:
                        nw = {"box": best["box"], "run": 1}
                    state["patrol_new"] = nw
                need = max(1, int(CONFIG.get("patrol_switch_confirm_frames", 2)))
                if isinstance(nw, dict) and int(nw.get("run", 0)) >= need:
                    old_dist = float(cur["dist"])
                    _patrol_set_lock(
                        state, best, key,
                        f"切换目标（{old_dist:.0f}→{best['dist']:.0f}px，"
                        f"近 {(1.0 - best['dist'] / old_dist) * 100.0:.0f}%）")
                    cur = best
                    switched = True
            else:
                state["patrol_new"] = None
        else:
            state["patrol_new"] = None
        use = cur
        if switched:
            meta["target"] = use["center"]
            meta["dist"] = use["dist"]
            return _delta(use)
        meta["target"] = use["center"]
        meta["dist"] = use["dist"]
        return _delta(use)

    # 当前锁定目标本帧没匹配到：按“秒”保持，避免帧率变化导致保持时长漂移
    # （原来按帧数：12FPS≈0.5s、40FPS≈0.15s，行为不稳定）。
    _now_p = time.monotonic()
    if new_frame:
        lock["lost_n"] = int(lock.get("lost_n", 0)) + 1
        if not lock.get("lost_at"):
            lock["lost_at"] = _now_p
    hold_s = max(0.05, float(CONFIG.get("patrol_lock_hold_s", 0.4)))
    lost_for = _now_p - float(lock.get("lost_at") or _now_p)
    if lost_for <= hold_s and lock.get("center"):
        if not lock.get("lost_logged"):
            lock["lost_logged"] = True
            _diag(f"巡逻目标短暂丢帧 {lost_for * 1000:.0f}ms/{hold_s * 1000:.0f}ms，"
                  f"沿用最后位置继续")
        cx, cy = lock["center"]
        d = math.hypot(rx - cx, ry - cy)
        meta["target"] = lock["center"]
        meta["box"] = tuple(lock["box"])
        meta["dist"] = d
        return (rx - cx, ry - cy, d), meta

    state["patrol_lock"] = None
    if not cands:
        _patrol_clear_lock(state, "目标丢失且无其他候选")
        return None, meta
    best = cands[0]
    _patrol_set_lock(state, best, key, "原目标丢失，改锁最近目标")
    meta["target"] = best["center"]
    meta["dist"] = best["dist"]
    return _delta(best)


def _me_in_platform_circle(mm, settings) -> bool:
    """黄菱形是否落在平台中心容错圈内（两边都是小地图局部像素）。"""
    pc = _platform_target(mm, settings)
    me = _realme_me_pos(mm)
    if pc is None or me is None:
        return False
    tol = max(0.0, float(settings.get("tolerance_px",
                                      CONFIG["tolerance_px"]) or 0.0))
    return math.hypot(me[0] - pc[0], me[1] - pc[1]) <= max(tol, 1.0)


def _patrol_teleport_conf(settings):
    """瞬移接近的开关/阈值/时序：界面设置优先，回落到 CONFIG。"""
    enabled = settings.get("patrol_teleport_enabled",
                           CONFIG["patrol_teleport_enabled"])
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    try:
        dist = float(settings.get("patrol_teleport_dist_px",
                                  CONFIG["patrol_teleport_dist_px"]) or 0.0)
    except (TypeError, ValueError):
        dist = float(CONFIG["patrol_teleport_dist_px"] or 0.0)
    order = str(settings.get("patrol_teleport_order")
                or CONFIG["patrol_teleport_order"]
                or "dir_then_key").strip().lower()
    if order not in ("dir_then_key", "key_then_dir"):
        order = "dir_then_key"
    return bool(enabled), max(0.0, dist), order


def _do_patrol_teleport(state, key, order, reason) -> bool:
    """执行一次「方向键 + 瞬移键」接近；无论成败都保证按键全部松开。

    两种时序（中间留短间隔，避免同帧冲突）：
      - dir_then_key：先按住方向键，再点瞬移键，最后松方向键；
      - key_then_dir：先点瞬移键，再按住方向键一小段，最后松开。
    返回 False 表示按键注入过程抛了异常。
    """
    tele = str(CONFIG["teleport_key"] or "g").strip().lower()
    gap = _rand_ms(CONFIG["patrol_teleport_gap_ms"])
    # 组合键内时差（默认关）：与瞬移自身 gap 取 max，模拟两键先后手差异
    _combo = CONFIG.get("human_combo_gap_ms", 0)
    if _combo:
        try:
            _combo_s = (_rand_ms(_combo) if isinstance(_combo, (list, tuple))
                        else max(0.0, float(_combo)))
        except (TypeError, ValueError):
            _combo_s = 0.0
        gap = max(gap, _combo_s)
    # 瞬移键按住时长用配置区间（默认 40~70ms），不再套用 100~200ms 的点按默认值
    g_pair = CONFIG.get("patrol_teleport_key_hold_ms") or (40.0, 70.0)
    try:
        g_lo, g_hi = float(g_pair[0]), float(g_pair[1])
    except (TypeError, ValueError, IndexError):
        g_lo, g_hi = 40.0, 70.0
    if g_hi < g_lo:
        g_lo, g_hi = g_hi, g_lo
    g_hold_ms = _rand_ms((max(1.0, g_lo), max(1.0, g_hi))) * 1000.0
    g_hold = g_hold_ms / 1000.0
    d_hold = _rand_ms(CONFIG["patrol_teleport_dir_hold_ms"])
    _diag(f"[拟人化] 瞬移键 {tele.upper()} 按住 {g_hold_ms:.0f}ms"
          f"（配置 {g_lo:.0f}~{g_hi:.0f}ms）")
    # 15% 概率交换两种时序；起手再加 50~150ms 停顿（人类会先瞄一下距离）
    if CONFIG["human_enabled"] and random.random() < 0.15:
        order = "key_then_dir" if order != "key_then_dir" else "dir_then_key"
        _diag(f"[拟人化] 瞬移时序随机切换为 {order}")
    if CONFIG["human_enabled"]:
        pre = _rand_ms((50, 150))
        _diag(f"[拟人化] 瞬移起手 {pre*1000:.0f}ms")
        if not _sleep_cancellable(state, pre):
            return True
    # 先确保没有 Z / 旧方向键残留，避免瞬移键和攻击/走位叠在同一帧
    old_dir = state.get("dir_held") or state.get("plat_dir")
    if old_dir and old_dir != key and CONFIG.get("human_enabled", True):
        _human_turn_transition(state, key, old_key=old_dir)
    _release_inputs(state, "瞬移接近前松开已有按键")
    ok = True
    try:
        if order == "key_then_dir":
            kb.down(tele)
            state["tp_g_held"] = True
            if not _sleep_cancellable(state, g_hold):
                return True          # 测谎开始：按键由 finally 统一松开
            kb.up(tele)
            state["tp_g_held"] = False
            if not _sleep_cancellable(state, gap):
                return True
            kb.down(key)
            state["dir_held"] = key
            if not _sleep_cancellable(state, d_hold):
                return True
            kb.up(key)
            state["dir_held"] = None
        else:
            kb.down(key)
            state["dir_held"] = key
            if not _sleep_cancellable(state, gap):
                return True
            kb.down(tele)
            state["tp_g_held"] = True
            if not _sleep_cancellable(state, g_hold):
                return True
            kb.up(tele)
            state["tp_g_held"] = False
            if not _sleep_cancellable(state, d_hold):
                return True
            kb.up(key)
            state["dir_held"] = None
    except Exception as exc:
        ok = False
        log(f"瞬移接近按键失败（{reason}）：{exc}")
    finally:
        _release_teleport_key(state, "瞬移收尾")
        _release_dir(state, "瞬移收尾")
        # 追怪瞬移不再固定发呆；调用方的 pending 会在新鲜识别帧到来时立即解锁。
    return ok


def _reset_after_teleport(state) -> None:
    """P2-H7: 瞬移后立刻清空旧视口追踪与定位速度外推缓存，避免旧帧反向拉回。"""
    state["realme_last_box"] = None
    state["realme_last_at"] = 0.0
    state["monster_tracker_tracks"] = []
    state["monster_tracker_stamp"] = None
    for _tr_key in ("monster_tracker", "fullmap_tracker"):
        _tr = state.get(_tr_key)
        if _tr is None:
            continue
        try:
            if hasattr(_tr, "bump_generation"):
                _tr.bump_generation()
            elif hasattr(_tr, "reset"):
                _tr.reset()
        except Exception:
            pass
    for _loc_obj in (globals().get("_FULLMAP_LOCATOR"), state.get("fullmap_locator_obj")):
        if _loc_obj is not None and hasattr(_loc_obj, "reset"):
            try:
                _loc_obj.reset()
            except Exception:
                pass
    _mc = globals().get("_FULLMAP_MOTION")
    if _mc is not None and hasattr(_mc, "reset_motion_cache"):
        try:
            _mc.reset_motion_cache()
        except Exception:
            pass


def _patrol_teleport_tick(state, delta, seq, target, settings,
                          landing_guard=None) -> bool:
    """平台巡逻的瞬移接近；返回 True 表示本帧由瞬移流程接管。

    - 只在「瞬移完成 +60ms 后采集的新识别帧」上判定瞬移是否有效（P2-H7），
      避免异步检测线程刚吐出的瞬移前旧帧误判撞墙/反向拉回；
    - 触发条件：距离 > 阈值、无 jc 抑制、冷却已过、未在退避期；
    - 触发后清空定位/怪物追踪缓存并等新鲜帧再决策。
    """
    enabled, threshold, order = _patrol_teleport_conf(settings)
    if not enabled or threshold <= 0:
        state["patrol_tp_pending"] = None
        return False
    probe = state.get("probe")
    if probe and probe[0] and not state.get("jc_suppress"):
        if state.get("patrol_tp_pending") is not None:
            _diag("攻击范围内已有怪物，取消待判定的瞬移")
            state["patrol_tp_pending"] = None
        return False
    dist = float(delta[2] or 0.0)
    now = time.monotonic()

    pending = state.get("patrol_tp_pending")
    if pending:
        tp_done_ts = float(pending.get("done_ts") or pending.get("at") or 0.0)
        snap_ts = state.get("_latest_snap_mono")
        mm_ts = state.get("_latest_mm_mono")
        # P2-H7: 不仅要求 seq 变化，还要求 snap 与 mm 采集时刻均晚于 tp_done_ts + 0.06s
        _frame_fresh = (
            (snap_ts is None or float(snap_ts) >= tp_done_ts + 0.06)
            and (mm_ts is None or float(mm_ts) >= tp_done_ts + 0.06)
        )
        if state.get("jc_suppress"):
            state["patrol_tp_pending"] = None
        elif (target is not None and pending.get("target") is not None
              and _frame_fresh
              and math.hypot(float(target[0]) - float(pending["target"][0]),
                             float(target[1]) - float(pending["target"][1])) > 40.0):
            state["patrol_tp_pending"] = None
        elif seq is None or seq == pending.get("seq") or not _frame_fresh:
            wait_s = max(0.08, float(CONFIG.get(
                "patrol_teleport_pending_max_s", 0.55)))
            if now - float(pending.get("at") or now) > wait_s:
                state["patrol_tp_pending"] = None
            else:
                return True
        else:
            state["patrol_tp_pending"] = None
            state["patrol_tp_last_seq"] = seq
            before = float(pending.get("dist") or 0.0)
            gained = before - dist
            need = max(float(CONFIG["patrol_teleport_min_gain_px"]),
                       before * 0.10)
            if gained >= need:
                _diag(f"瞬移接近生效：{before:.0f}→{dist:.0f}px"
                      f"（缩短 {gained:.0f}px）")
            else:
                backoff = float(CONFIG["patrol_teleport_fail_backoff_s"])
                state["patrol_tp_block_until"] = time.monotonic() + backoff
                log(f"平台巡逻：瞬移未见效（{before:.0f}→{dist:.0f}px，"
                    f"缩短不足 {need:.0f}px，可能撞墙）；"
                    f"退回普通走位，{backoff:g}s 内不再瞬移")

    if state.get("jc_suppress"):
        return False
    if dist <= threshold:
        return False
    if seq is None or seq == state.get("patrol_tp_last_seq"):
        return False
    dx = float(delta[0] or 0.0)
    h_ratio = max(0.0, min(1.0, float(CONFIG.get(
        "patrol_teleport_min_h_ratio", 0.5))))
    if dist <= 0.0 or abs(dx) < max(2.0, dist * h_ratio):
        if abs(dx) >= 2.0:
            _diag(f"瞬移跳过：横向 {abs(dx):.0f}px 不足总距离 {dist:.0f}px 的 "
                  f"{h_ratio * 100:.0f}%")
        return False
    if now < float(state.get("patrol_tp_next_at") or 0.0):
        return False
    if now < float(state.get("patrol_tp_block_until") or 0.0):
        return False

    key = "left" if dx > 0 else "right"
    if landing_guard is not None and not landing_guard(key, dx, dist):
        _log_once_platform("combat_tp_cliff", "P8 瞬移落点预演被悬崖/围栏护栏否决，退回闭环走位")
        return False
    reason = f"距目标 {dist:.0f}px > {threshold:.0f}px"
    ok = _do_patrol_teleport(state, key, order, reason)
    tp_done_ts = time.monotonic()
    # patrol_teleport_cooldown_s 的单位是秒，用 _rand_s（右偏对数正态，秒制不换算）
    cooldown = _rand_s(CONFIG["patrol_teleport_cooldown_s"])
    state["patrol_tp_next_at"] = tp_done_ts + cooldown
    state["patrol_tp_last_seq"] = seq
    # 瞬移是跳变：旧的方向/速度/补跳/追踪基线全部作废，下一帧重新判定
    state["plat_seq"] = None
    state["plat_me"] = None
    _reset_jump_state(state, "瞬移")
    _reset_after_teleport(state)
    if not ok:
        state["patrol_tp_pending"] = None
        state["patrol_tp_block_until"] = tp_done_ts + float(
            CONFIG["patrol_teleport_fail_backoff_s"])
        return True
    state["patrol_tp_pending"] = {"seq": seq, "dist": dist,
                                  "target": target,
                                  "at": tp_done_ts,
                                  "done_ts": tp_done_ts}
    _diag(f"平台巡逻：{reason}，瞬移接近（{key} + "
          f"{str(CONFIG['teleport_key']).upper()}，时序={order}），"
          f"冷却 {cooldown * 1000:.0f}ms")
    return True


def _combat_screen_group_delta(state, delta, meta):
    """平台巡逻/双层/多层的屏幕坐标聚怪；安全边界仍由原模式执行。"""
    state["patrol_group_move"] = False
    state["patrol_combat_plan"] = None
    if delta is None or not CONFIG.get("group_enemy_enabled", False):
        return delta
    cands = list(meta.get("candidate_list") or [])
    realme = meta.get("realme")
    if not cands or realme is None:
        return delta
    try:
        from fullmap_combat import scanline_stand
        rx, ry = (float(realme[0]), float(realme[1]))
        if state.get("active_mode") in ("dual_layer", "multi_layer"):
            # 多层画面的其他层怪物不能参与本层站位，否则会把角色拉到平台边缘空挥。
            dy_max = max(0.0, float(CONFIG.get(
                "dual_layer_same_layer_dy_px",
                float(CONFIG.get("attack_dy_max_px", 45)) + 10.0)))
            cands = [c for c in cands
                     if abs(float(c["center"][1]) - ry) <= dy_max]
            if not cands:
                return delta
        radius = max(1.0, min(float(ATTACK_RANGE.get("left", 240)),
                              float(ATTACK_RANGE.get("right", 240))))
        plan = scanline_stand([float(c["center"][0]) for c in cands], radius,
                              current_x=rx,
                              center_bias=float(CONFIG.get("combat_center_bias", 0.35)))
    except Exception as exc:
        _log_once_platform("combat_screen_err", f"P8 屏幕聚怪不可用：{type(exc).__name__}: {exc}")
        return delta
    if plan is None:
        return delta
    covered = [cands[i] for i in plan.covered if 0 <= i < len(cands)] or cands
    target_y = sum(float(c["center"][1]) for c in covered) / len(covered)
    target = (float(plan.x), float(target_y))
    dx, dy = rx - target[0], ry - target[1]
    dist = math.hypot(dx, dy)
    needs_move = abs(plan.x - rx) > max(0.0, float(
        CONFIG.get("combat_screen_arrive_tol_px", 18.0)))
    meta["target"] = target
    meta["dist"] = dist
    meta["combat_group"] = {"coverage": plan.coverage,
                            "current": plan.current_coverage,
                            "needs_move": needs_move,
                            "interval": plan.interval}
    state["patrol_group_move"] = needs_move
    state["patrol_combat_plan"] = dict(meta["combat_group"], target=target)
    return (dx, dy, dist)


def _platform_patrol_tick(state, snap, mm, settings) -> None:
    """平台巡逻：黄菱形在平台容错圈内才攻击/寻怪；圈外一律回平台中心。"""
    state["probe_diag"] = None          # 本帧是否真的调用了 probe，由下面重新写入

    # === 安全区门控（全局门控的补充：在寻怪/走位前先冻结）===
    safe_zones = settings.get("safe_zones") if isinstance(settings, dict) else None
    now = time.monotonic()
    pull_until = state.get("safety_pull_until", 0.0)
    if safe_zones and (now < pull_until):
        _release_dir(state, "安全区拉回冷却：冻结寻怪走位")
        _z_release(state, "安全区拉回冷却")
        return

    if mm is None or mm.me is None:
        # 黄菱形丢失：沿用平台挂机的丢失处理（松键等待 / 记忆兜底）
        state["patrol_target"] = None
        state["patrol_tp_pending"] = None
        _reset_jump_state(state, "巡逻时小地图丢失")
        _platform_tick(state, snap, mm, settings)
        return

    # 1) 中心圈判断最优先：不在容错圈内时，即使攻击范围内有怪也不打，
    #    回退原平台挂机逻辑（走回平台中心）；回到圈内下一帧才开始攻击/寻怪。
    if not _me_in_platform_circle(mm, settings):
        _attack_diag(state, "circle_out", in_circle=False)
        state["patrol_tp_pending"] = None
        if state.get("patrol_target") is not None:
            state["patrol_target"] = None
            state["plat_stuck_t0"] = None
            state["platform_stuck"] = 0
        _platform_tick(state, snap, mm, settings)
        return

    # 2) 先形成聚怪站位；若当前已在最大覆盖区间的中心容差内，再交原攻击流程。
    delta, meta = _patrol_target(snap, state, mm, settings)
    delta = _combat_screen_group_delta(state, delta, meta)
    group = meta.get("combat_group") or {}
    group_move = bool(group.get("needs_move"))
    state["patrol_group_move"] = group_move
    has = False
    why = "没有识别结果"
    if snap is not None:
        has, why, mbox, rbox, _detail = _attack_probe(
            snap, state, mm, False)
    if has and not state.get("jc_suppress") and not group_move:
        _attack_diag(state, "patrol_has", in_circle=True)
        state["patrol_tp_pending"] = None
        _release_dir(state, "巡逻进入攻击范围")
        state["plat_seq"] = None
        state["plat_stuck_t0"] = None
        state["platform_stuck"] = 0
        state["converged"] = True
        _reset_jump_state(state, "巡逻进入攻击范围")
        # 巡逻→攻击站定：松方向键后随机等一下再开打，避免从走切到打太丝滑
        if CONFIG["human_enabled"]:
            pause = _rand_ms(CONFIG["human_attack_stand_ms"])
            _diag(f"[拟人化] 巡逻到站定 {pause*1000:.0f}ms 再开打")
            sleep(pause)
            # 站定已经等过一次，让 _attack_cycle 跳过「新目标反应」那一段，
            # 否则走→打会被拆成两段停顿。
            state["atk_no_reaction"] = True
        _attack_cycle(state, why, snap, mbox, rbox)
        return

    # 3) 圈内：向扫描线最大覆盖站位接近，而非只追最近一只怪。
    state["patrol_target_source"] = meta.get("source")
    state["patrol_target_dist"] = meta.get("dist")
    if delta is None:
        _attack_diag(state, "patrol_idle", in_circle=True,
                     dist=meta.get("dist"))
        state["patrol_tp_pending"] = None
        if state.get("patrol_target") is not None:
            state["patrol_target"] = None
            state["plat_stuck_t0"] = None
            state["platform_stuck"] = 0
        _reset_jump_state(state, "巡逻目标不可用")
        # 寻怪长方形内没有怪：就地待机，不回平台中心。
        _release_inputs(state, "巡逻寻怪范围内没有目标，就地待机")
        state["plat_seq"] = None
        state["converged"] = False
        _log_once_platform(
            "patrol_none",
            f"平台巡逻：realme 寻怪长方形 {meta['w']:.0f}×{meta['h']:.0f}px "
            f"内没有 monster*，就地待机（不回平台中心）")
        return
    _PLATFORM_LOGGED.discard("patrol_none")
    target = meta.get("target")
    if state.get("patrol_target") != target:
        state["patrol_target"] = target
        state["plat_stuck_t0"] = None
        state["platform_stuck"] = 0
        _reset_jump_state(state, "巡逻目标变化")
        _diag(
            f"平台巡逻：寻怪长方形 {meta['w']:.0f}×{meta['h']:.0f}px"
            f"（realme 屏幕像素），候选 {meta['candidates']} 个，"
            f"目标 {target[0]:.0f},{target[1]:.0f}，"
            f"距 realme {float(meta.get('dist') or 0.0):.0f}px，来源={meta.get('source')}")
    # 距离超过阈值时先走「方向键 + 瞬移键」接近；小于阈值/冷却中自动回落普通走位
    if _patrol_teleport_tick(state, delta, getattr(mm, "seq", None),
                             target, settings):
        return
    _platform_tick(state, snap, mm, settings, patrol_delta=delta)


_FULLMAP_LOCATOR = None
_FULLMAP_LAST_LOG = 0.0
_FULLMAP_LAST_LOG_KEY = None   # 影子日志变化门控：内容无变化不重复输出
_FULLMAP_STAT_AT = 0.0


def _fullmap_dot_saturated(mm) -> bool:
    """黄点是否贴住小地图内框边缘（宿主 locator 字段；没有该字段时为 False）。"""
    loc = getattr(mm, "locator", None) if mm is not None else None
    if not isinstance(loc, dict):
        return False
    return bool(loc.get("saturated")) and str(loc.get("edge") or "none") != "none"


def _fullmap_csv_meta(loc) -> dict:
    """伪代码 §12 的宿主定位诊断列（缺字段留空，不臆造 0）。

    主 tick 采样与走位循环补样共用，保证同一份 CSV 的列语义一致。
    """
    loc = loc if isinstance(loc, dict) else {}
    off = loc.get("world_offset") or [None, None]
    snap = loc.get("snapped_pos") or [None, None]
    return {
        "inner_box": loc.get("auto"),
        "offset_x": off[0] if len(off) > 0 else None,
        "offset_y": off[1] if len(off) > 1 else None,
        "match_score": loc.get("world_match_score"),
        "match_reason": loc.get("world_match_reason"),
        "snap_x": snap[0] if len(snap) > 0 else None,
        "snap_y": snap[1] if len(snap) > 1 else None,
        "path": "canvas>world>snap" if loc.get("world_pos") else "canvas",
    }


def _fullmap_calib_walk_tick(state, now):
    """全图巡路 · 标定步：脚本自己按方向键走一趟，采带真实方向标签的样本。

    返回本帧应按住的方向（-1 左 / 0 松键 / +1 右）。整趟只走一轮，
    走完把 state["fullmap_walk"]["done"] 置 True，之后不再按键。
    按住的键记在 state["fullmap_walk"]["key"] 里，与 dir_held/dl_dirs 无关，
    所以每帧的 _release_inputs 不会把它松掉。
    """
    plan = CONFIG.get("fullmap_calib_walk_plan") or ()
    st = state.get("fullmap_walk")
    if not isinstance(st, dict):
        st = {"i": 0, "t": now, "key": None, "done": False}
        state["fullmap_walk"] = st
        log("[全图·标定] 开始标定步：%s" % (
            " → ".join("%s%.1fs" % (d, float(s)) for d, s in plan),))

    def _release():
        key = st.get("key")
        if key:
            try:
                kb.up(key)
            except Exception as exc:      # noqa: BLE001 - 松键失败只记日志
                log(f"[全图·标定] 松开 {key} 失败：{exc}")
            st["key"] = None

    def _stage_duration():
        if st.get("duration_i") != st["i"]:
            base = max(0.0, float(plan[st["i"]][1]))
            st["duration"] = (_human_hold_s(base, sigma=0.20)
                              if CONFIG.get("human_enabled", True) else base)
            st["duration_i"] = st["i"]
        return max(0.0, float(st.get("duration") or 0.0))

    # 到点就推进阶段（可能一帧跨过多个短阶段）；每段只采样一次，避免逐帧重抽
    # 让实际时长被压成区间下限。标定仍按真实单调时钟测量，不假定固定长度。
    while st["i"] < len(plan) and now - float(st["t"]) >= _stage_duration():
        st["i"] += 1
        st["t"] = now

    if st["i"] >= len(plan):
        _release()
        st["done"] = True
        log("[全图·标定] 标定步结束，恢复影子待机（阶段2 对照继续统计）")
        return 0

    want = str(plan[st["i"]][0] or "").strip().lower()
    key = want if want in ("left", "right") else None
    if key != st.get("key"):
        old_key = st.get("key")
        if old_key and key and CONFIG.get("human_enabled", True):
            _human_turn_transition(state, key, old_key=old_key, release=_release)
        else:
            _release()
        if key:
            try:
                kb.down(key)
            except Exception as exc:      # noqa: BLE001 - 按不下就跳过本段
                log(f"[全图·标定] 按下 {key} 失败：{exc}")
                key = None
        st["key"] = key
        st["t"] = time.monotonic()      # 转身过渡不计入本段有效标定时长
        if key:
            log("[全图·标定] 按住 %s（%.2fs）" % (key, _stage_duration()))
    if key == "right":
        return 1
    if key == "left":
        return -1
    return 0


def _fullmap_walk_abort(state, reason="") -> None:
    """离开全图巡路时兜底：把标定步按住的方向键松掉，避免一直按着。"""
    st = state.get("fullmap_walk")
    if not isinstance(st, dict):
        return
    key = st.get("key")
    if key:
        try:
            kb.up(key)
        except Exception:      # noqa: BLE001 - 停机兜底，失败由宿主补发
            pass
        st["key"] = None
    if not st.get("done"):
        st["done"] = True
        log("[全图·标定] 标定步中止" + (f"（{reason}）" if reason else ""))


_FULLMAP_GRAPH_CACHE: dict = {}
_FULLMAP_FILTERED_GRAPH: dict = {}     # 拉黑过滤后的拓扑缓存（不落盘，按拉黑组合复用）
_FULLMAP_MOTION = None


class _FullmapKbDriver:
    """把脚本底层键盘 kb 适配成 MotionDriver（down/up/tap）。

    全链路拟人化（需求 8）：所有按键都按右偏对数正态采样，并在方向反转时
    插入人味过渡（旧方向收脚 → 枢轴 → 小概率反点），不再出现「松键立刻反向」
    的机械感。关闭 human_enabled 时整层退化为直通。
    """

    # walk_to_x 换向时不预先 key_up 旧方向，直接 key_down 新方向交给 _turn 做转身过渡（#17）
    handles_direction_switch = True
    # 支持 key_down(key, react=False)：占空比续按/连续脉冲跳过起步反应延迟（#11/#12）
    supports_react_kw = True

    def __init__(self):
        self._held = None
        self._human = bool(CONFIG.get("human_enabled", True))
        self._resume_until = 0.0       # arm_resume 窗口：落地续跑用短起步延迟（#1）
        # 方向按键的实际按下区间 [(t0, t1, ±1)]；_span_open 为当前未结束的段。
        # 巡路动作是阻塞执行的，tick 结束时键已松开，仅凭"采样瞬间的 _held"
        # 永远拿不到方向（实测标定 CSV 97% 是 dir=0），必须按时间段还原。
        self._dir_spans = []
        self._span_open = None
        # 物理按住中的键集合（方向/上/下/跳跃等）：_hard_release_move_keys 收尾时
        # 只补发真实按住的键，不再每帧对四个方向键无条件发空 up。
        self._down = set()

    def _sync_config(self) -> None:
        self._human = bool(CONFIG.get("human_enabled", True))

    def _min_press(self) -> float:
        return max(0.0, float(CONFIG.get("human_min_press_ms", 60))) / 1000.0

    @property
    def direction(self) -> int:
        """当前按住的方向键（+1 右 / -1 左 / 0 无），供标定 CSV 记录真实 dir。

        标定需要"起步段"的方向标签；巡路期间按键由本 driver 发出，
        `direction_from_state()` 读不到，所以必须从这里取。
        """
        if self._held == "right":
            return 1
        if self._held == "left":
            return -1
        return 0

    @staticmethod
    def _dir_of(key) -> int:
        return 1 if key == "right" else (-1 if key == "left" else 0)

    def _span_start(self, key) -> None:
        d = self._dir_of(key)
        if not d:
            return
        self._span_close()
        self._span_open = (time.monotonic(), d)

    def _span_close(self) -> None:
        if self._span_open is None:
            return
        t0, d = self._span_open
        self._span_open = None
        t1 = time.monotonic()
        if t1 <= t0:
            return
        self._dir_spans.append((t0, t1, d))
        if len(self._dir_spans) > 240:      # 只留近期区间，长跑不涨内存
            del self._dir_spans[:-120]

    def force_release(self) -> None:
        """外部强松方向键（_hard_release_move_keys）：同步跟踪态与按键区间。"""
        self._span_close()
        self._held = None

    def arm_resume(self, window_s: float = 0.8) -> None:
        """到台续跑：接下来 window_s 内从静止起步用短反应延迟（fullmap_resume_start_ms）。"""
        self._resume_until = time.monotonic() + max(0.0, float(window_s))

    def held_keys(self):
        """当前物理按住中的键列表（收尾强松只针对真实按住的键）。"""
        return list(self._down)

    def release_held(self):
        """强松全部按住中的键：逐个补发 up，返回已释放的键列表。"""
        released = []
        for key in list(self._down):
            try:
                kb.up(key)
            except Exception:
                continue            # 留在 _down 里，下次收尾再补发
            self._down.discard(key)
            released.append(key)
        self.force_release()
        return released

    def swap_direction(self, new_key) -> None:
        """跳抓起跳专用：立刻把横向方向换成 new_key，绕过 key_down 的起步延迟。

        正常走路仍走 key_down（保留 human_move_start_ms 起步反应 + 换向过渡）；
        这里只在「已运动中、需瞬时切到起跳方向」时用。三种状态都不抖键、不 sleep：
          - 已按住 new_key：保持不动（_held==new_key，_turn 的 old==new 分支本就不 sleep）
          - 按住反方向：先松旧键再按新键，避免左右同按把角色推反
          - 没按键：直接按新键，不走 _turn 在 old is None 时的 80~240ms 起步 sleep
        真人跑跳本就是按着方向起跳的，先松键再愣 0.1~0.2s 反而是机械假象（实测会
        让角色带反向惯性离地、绳在右却飞不动/反飞，抓空）。
        """
        self._sync_config()
        try:
            if new_key not in ("left", "right"):
                return
            if self._held == new_key:
                return
            if self._held in ("left", "right"):
                kb.up(self._held)
                self._down.discard(self._held)
                self._span_close()
                self._held = None
            kb.down(new_key)
            self._down.add(new_key)
            self._held = new_key
            self._span_start(new_key)
        except Exception:
            pass

    def direction_since(self, t0, t1) -> int:
        """[t0, t1] 内实际按住时长最多的方向（+1/-1/0）。

        标定要的是「这段位移是谁推出来的」，所以按区间重叠时长取多数方向；
        覆盖不足区间 15%（且不足 50ms）视为没按，避免把收尾的零星点按
        标成整段加速。
        """
        try:
            t0, t1 = float(t0), float(t1)
        except (TypeError, ValueError):
            return 0
        if t1 <= t0:
            return self.direction
        spans = list(self._dir_spans)
        if self._span_open is not None:
            spans.append((self._span_open[0], t1, self._span_open[1]))
        acc = {1: 0.0, -1: 0.0}
        for s0, s1, d in spans:
            lo, hi = max(t0, s0), min(t1, s1)
            if hi > lo:
                acc[d] += hi - lo
        best = 1 if acc[1] >= acc[-1] else -1
        held = acc[best]
        if held < max(0.05, 0.15 * (t1 - t0)):
            return 0
        return best

    def _ms(self, key, default: float) -> float:
        """按配置区间右偏采样，返回秒；拟人化关闭时用 default。"""
        pair = CONFIG.get(key)
        if not self._human or not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return default
        return _rand_ms(pair)

    def _turn(self, new_key, react: bool = True) -> None:
        """方向反转的拟人过渡：惯性走一点 → 收脚 →（偶尔反点）→ 枢轴间隔。"""
        old = self._held
        if old == new_key or new_key not in ("left", "right"):
            return
        if not self._human:
            # 拟人化关闭：换向仍要先松旧方向键，不能左右同按
            if old in ("left", "right"):
                try:
                    kb.up(old)
                    self._down.discard(old)
                    self._span_close()
                finally:
                    self._held = None
            return
        if old is None:
            if not react:
                return          # #11 占空比续按/连续脉冲：跳过起步反应延迟
            # 落地/到台续跑窗口内（arm_resume）用短反应延迟；新任务起步仍用完整起步延迟
            if time.monotonic() < float(getattr(self, "_resume_until", 0.0)):
                _interruptible_sleep(self._ms("fullmap_resume_start_ms", 0.05))
            else:
                _interruptible_sleep(self._ms("human_move_start_ms", 0.16))
            return
        if old not in ("left", "right"):
            return
        try:
            _interruptible_sleep(self._ms("human_turn_follow_ms", 0.10))   # 人还在往前走
            kb.up(old)
            self._down.discard(old)
            self._held = None
            self._span_close()
            if random.random() < float(CONFIG.get("human_turn_overshoot_prob", 0.0)):
                ovs = float(CONFIG.get("human_turn_overshoot_tap_ms", 45))
                _tap_key(old, f"全图换向反按 {old.upper()}", ovs)
            _interruptible_sleep(self._ms("human_turn_windup_ms", 0.05))   # 收脚到转向的间隔
        except Exception:
            pass

    def key_down(self, key, react: bool = True):
        self._sync_config()
        try:
            self._turn(key, react=react)
            kb.down(key)
            self._down.add(key)
            if key in ("left", "right"):
                self._held = key
                self._span_start(key)
        except Exception:
            pass

    def key_up(self, key):
        try:
            kb.up(key)
            self._down.discard(key)
        finally:
            if key in ("left", "right"):
                self._span_close()
            if self._held == key:
                self._held = None

    def tap(self, key, duration):
        """按住 tap：时长右偏抖动 + 最短按住下限，方向键同样走转身过渡。"""
        self._sync_config()
        dur = max(0.0, float(duration))
        dur = _human_hold_s(
            dur, min_s=self._min_press() if self._human else 0.0)
        try:
            self._turn(key)
            kb.down(key)
            self._down.add(key)
            self._span_start(key)
            _interruptible_sleep(dur)
        finally:
            self._span_close()
            try:
                kb.up(key)
                self._down.discard(key)
            except Exception:
                pass


def _fullmap_get_graph(loc):
    """按 locator.map_id 加载 maps/<id>.json 并构建拓扑图（按 id 缓存）。"""
    mid = str((loc or {}).get("map_id") or "").strip()
    if not mid:
        return None
    if mid in _FULLMAP_GRAPH_CACHE:
        return _FULLMAP_GRAPH_CACHE[mid]
    graph = None
    try:
        import json as _json
        import fullmap_graph as _fg
        path = os.path.join(r"E:\w11\XUEXI\mxdjson\data\maps", mid + ".json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                data = _json.load(fh)
            graph = _fg.PlatformGraphBuilder().build(data)
            log("[全图·拓扑] map=%s 平台=%d 边=%d" % (
                mid, len(graph.nodes), len(graph.edges)))
        else:
            log("[全图·拓扑] 未找到地图文件 %s" % path)
    except Exception as exc:
        log("[全图·拓扑] 构建失败：%s" % exc)
        graph = None
    _FULLMAP_GRAPH_CACHE[mid] = graph
    return graph


def _fullmap_selected_blacklist(mm):
    """宿主「拉黑平台」多选 → (platform_ids, ladder_ids) 两个集合；空 = 不拉黑。"""
    try:
        settings = getattr(mm, "settings", None) or {}
    except Exception:
        return set(), set()
    raw = (settings.get("fullmap_platform_blacklist")
           if isinstance(settings, dict) else None)
    pids, lids = set(), set()
    if isinstance(raw, dict):
        for key, bucket in (("platforms", pids), ("ladders", lids)):
            vals = raw.get(key)
            if not isinstance(vals, (list, tuple, set)):
                continue
            for value in vals:
                try:
                    bucket.add(int(value))
                except (TypeError, ValueError):
                    continue
    return pids, lids


def _fullmap_filtered_graph(base, blocked_lids):
    """按「拉黑绳/梯」从拓扑里剔除梯绳及引用它们的边（不改原图与落盘缓存）。

    拉黑平台不走这里：用户口径是「不把它当平台/不作为巡路目标，路过也没事」，
    由 FSM 的 get_blocked_pids 把它排除出目标池即可，拓扑节点和边都保留；
    拉黑绳/梯：从 ladders 删掉；ladder_id/target_ladder_id 引用它的边
    （CLIMB_* / JUMP_GRAB / JUMP_ROPE_*）一并删掉 → 不再抓/爬这根绳。
    空拉黑直接返回原图（零开销）；同一组合复用缓存对象，FSM 不会反复重建。
    """
    if base is None:
        return None
    if not blocked_lids:
        return base
    key = (id(base), tuple(sorted(int(v) for v in blocked_lids)))
    hit = _FULLMAP_FILTERED_GRAPH.get(key)
    if hit is not None:
        return hit
    try:
        import fullmap_graph as _fg
        nodes = dict(base.nodes)
        ladders = [ld for ld in (getattr(base, "ladders", None) or [])
                   if int(getattr(ld, "id", -1)) not in blocked_lids]
        edges = []
        for e in (getattr(base, "edges", None) or []):
            _lid = getattr(e, "ladder_id", None)
            _tlid = getattr(e, "target_ladder_id", None)
            if _lid is not None and int(_lid) in blocked_lids:
                continue
            if _tlid is not None and int(_tlid) in blocked_lids:
                continue
            edges.append(e)
        g = _fg.PlatformGraph(str(getattr(base, "map_id", "") or ""),
                              nodes, ladders, edges,
                              portals=list(getattr(base, "portals", None) or []))
    except Exception:
        return base
    _FULLMAP_FILTERED_GRAPH[key] = g
    return g


def _combat_monster_key(monster):
    track_id = getattr(monster, "track_id", None)
    if track_id is not None:
        return ("track", int(track_id))
    try:
        return ("box", tuple(round(float(v), 1) for v in monster.screen_xyxy))
    except (TypeError, ValueError, AttributeError):
        return ("unknown", id(monster))


def _combat_scale_online(state, mm, meta, fallback):
    """scale 在线校准：黄点位移（×2^mag→世界px）与 realme 屏幕位移比值的低通估计。

    只有两路位移都足够大、方向一致、时间窗 ≤1s 的样本才计入；样本数达到
    combat_scale_min_samples 后才接管，结果始终夹在 [0.3, 3.0]。
    """
    try:
        alpha = max(0.02, min(0.9, float(CONFIG.get("combat_scale_alpha", 0.10))))
        min_n = max(2, int(CONFIG.get("combat_scale_min_samples", 6)))
    except (TypeError, ValueError):
        alpha, min_n = 0.10, 6
    now = time.monotonic()
    rp = meta.get("realme")
    me = _realme_me_pos(mm)
    prev = state.get("combat_scale_prev")
    if (rp is not None and me is not None and prev is not None
            and now - float(prev[2]) <= 1.0):
        sdx = float(rp[0]) - float(prev[0])
        mdx = float(me[0]) - float(prev[1])
        if abs(sdx) >= 10.0 and abs(mdx) >= 2.0 and sdx * mdx > 0:
            loc = getattr(mm, "locator", None) or {}
            ws = loc.get("world_scale")
            k = 16.0
            try:
                if ws and float(ws[0]) > 0:
                    k = 1.0 / float(ws[0])
            except (TypeError, ValueError, IndexError):
                k = 16.0
            est = abs(mdx) * k / abs(sdx)
            est = min(3.0, max(0.3, float(est)))
            cur = min(3.0, max(0.3, float(state.get("combat_scale_est") or fallback)))
            state["combat_scale_est"] = (1.0 - alpha) * cur + alpha * est
            state["combat_scale_n"] = int(state.get("combat_scale_n", 0)) + 1
    if rp is not None and me is not None:
        state["combat_scale_prev"] = (float(rp[0]), float(me[0]), now)
    est = float(state.get("combat_scale_est") or fallback)
    if int(state.get("combat_scale_n", 0)) >= min_n:
        return min(3.0, max(0.3, est))
    return fallback


def _fullmap_combat_decide(state, snap, mm, settings, now):
    """把主视口检测换到世界系并运行 P8；本函数只决策，不直接按键。"""
    state["combat_probe_filter"] = None
    state["combat_probe_filter_key"] = None
    state["combat_world_monsters"] = []      # 本帧同平台怪（世界坐标），供 attack→engage 靠近用
    if not CONFIG.get("combat_brain_enabled", True) or snap is None or mm is None:
        return None
    loc = getattr(mm, "locator", None) or {}
    wp = loc.get("world_pos")
    graph = _fullmap_get_graph(loc)
    if not wp or graph is None:
        return None
    _delta, meta = _patrol_target(snap, state, mm, settings)
    realme = meta.get("realme")
    if realme is None:
        return None
    try:
        from fullmap_combat import CombatBrain, CombatDecision, WorldRect
        scale = float(CONFIG.get("combat_screen_to_world", 1.0))
        if not math.isfinite(scale) or scale <= 0:
            scale = 1.0
        if bool(CONFIG.get("combat_scale_online_enabled", False)):
            scale = _combat_scale_online(state, mm, meta, scale)
        # 本帧实际使用的 scale 落盘，供 _fullmap_combat_motion 的瞬移预演复用，
        # 保证决策与执行的换算口径一致。
        state["combat_scale_used"] = scale
        wx0, wy0 = float(wp[0]), float(wp[1])
        # 设计方案（视频 f36）「16px 量化区间内绝不回拉格心」：决策与走位必须用
        # 同一套连续位置。走位器 walk_to_x 用 _fine_x 判到位；若这里仍用量化
        # world_pos，两者可差到 ±24px（>站位容差 18），就会出现「走位器认为
        # 已到位、brain 仍判 engage」→ 每帧 instant walk_to_x 返回 True 却
        # 永不进攻击分支（聚怪站位后站桩不打怪）。这里统一取连续位置。
        _cur_x = wx0
        try:
            _mc = _fullmap_get_motion(mm, state)
            _fx = _mc._fine_x((wx0, wy0)) if _mc is not None else None
            if (_fx is not None and math.isfinite(float(_fx))
                    and abs(float(_fx) - wx0) <= 24.0):
                _cur_x = float(_fx)
        except Exception:
            _cur_x = wx0
        rx, ry = float(realme[0]), float(realme[1])
        pid = loc.get("platform_id")
        world_monsters = []
        for cand in meta.get("candidate_list") or []:
            mx, my = (float(cand["center"][0]), float(cand["center"][1]))
            wx, wy = wx0 + (mx - rx) * scale, wy0 + (my - ry) * scale
            nd = graph.node_at(wx, wy + 45.0, y_tol=90.0)
            if pid is not None and (nd is None or int(nd.id) != int(pid)):
                continue
            world_monsters.append({
                "x": wx, "y": wy, "track_id": cand.get("track_id"),
                "box": cand.get("box"), "screen_center": cand.get("center"),
            })
        state["combat_world_monsters"] = world_monsters
        fence_raw = settings.get("combat_fence")
        fence_configured = isinstance(fence_raw, dict) and bool(fence_raw)
        fence = WorldRect.from_dict(settings.get("combat_fence_world"))
        if fence_configured:
            allowed = set()
            if fence is not None:
                for monster in world_monsters:
                    if fence.contains(monster["x"], monster["y"]):
                        if monster.get("track_id") is not None:
                            allowed.add(("track", int(monster["track_id"])))
                        if monster.get("box") is not None:
                            allowed.add(("box", tuple(round(float(v), 1)
                                                     for v in monster["box"])))
            state["combat_probe_filter"] = lambda det: _combat_monster_key(det) in allowed
            state["combat_probe_filter_key"] = ("fence", getattr(snap, "seq", None),
                                                getattr(mm, "seq", None), len(allowed))
            lock = state.get("attack_lock") or {}
            lock_track = lock.get("track_id")
            lock_box = lock.get("box")
            lock_keys = set()
            if lock_track is not None:
                lock_keys.add(("track", int(lock_track)))
            if lock_box is not None:
                lock_keys.add(("box", tuple(round(float(v), 1) for v in lock_box)))
            if lock and not (lock_keys & allowed):
                state["attack_lock"] = None
                _schedule_z_release(state, "电子围栏排除栏外锁定目标")
        brain = state.get("combat_brain")
        if brain is None:
            brain = CombatBrain(
                radius=float(CONFIG.get("combat_skill_radius_world_px", 240.0)),
                edge_margin=float(CONFIG.get("combat_edge_margin_world_px", 25.0)),
                center_bias=float(CONFIG.get("combat_center_bias", 0.35)),
                arrive_tol=float(CONFIG.get("combat_arrive_tol_world_px", 18.0)),
                clear_confirm_s=float(CONFIG.get("combat_clear_confirm_s", 0.25)),
                camp_delay_s=float(CONFIG.get("combat_camp_delay_s", 1.0)),
                early_return_step=float(CONFIG.get("combat_early_return_step_world_px", 120.0)),
                heat_half_life_s=float(CONFIG.get("combat_heat_half_life_s", 45.0)))
            state["combat_brain"] = brain
        node = graph.nodes.get(int(pid)) if pid is not None else None
        bounds = (node.x_min, node.x_max) if node is not None else None
        # 视野盲区判据：candidate_list 为空只说明「屏幕内没有怪」，不等于
        # 「平台清场」——超出识别区视野的平台段上可能有怪（YOLO 看不到）。
        # 仅当整段平台 x 都落入识别区视野内（留 combat_visible_margin_px 余量）
        # 才允许 visible_clear=True，否则交还巡逻（P8 返回 patrol），避免误触
        # L3 折返 / L4 蹲点把角色送向盲区怪群。
        _visible_clear = not bool(meta.get("candidate_list"))
        if (_visible_clear and node is not None and wp is not None
                and bool(CONFIG.get("combat_visible_check_enabled", True))):
            try:
                _reg = getattr(snap, "region", None)
                if (_reg is not None and len(_reg) >= 4
                        and scale > 0 and math.isfinite(rx)):
                    _vm = float(CONFIG.get("combat_visible_margin_px", 20.0) or 0.0)
                    _vx0 = float(_reg[0]) + _vm
                    _vx1 = float(_reg[0]) + float(_reg[2]) - _vm
                    _slo = rx + (float(node.x_min) - wx0) / scale
                    _shi = rx + (float(node.x_max) - wx0) / scale
                    _visible_clear = _slo >= _vx0 and _shi <= _vx1
                    if not _visible_clear:
                        _log_once_platform(
                            "combat_blind_p%d" % int(node.id),
                            "[P8] 平台 P%d 超出识别区视野（屏幕 %.0f~%.0f vs "
                            "视野 %.0f~%.0f），不判清场，交还巡逻" % (
                                int(node.id), _slo, _shi, _vx0, _vx1))
                else:
                    # 视野不可知（region 缺失等）：保守按盲区处理
                    _visible_clear = False
            except (TypeError, ValueError, IndexError):
                _visible_clear = False
        decision = brain.update(
            now=float(now), seq=getattr(snap, "seq", None),
            map_id=str(loc.get("map_id") or ""), platform_id=pid,
            current_x=_cur_x, current_y=wy0, platform_bounds=bounds,
            monsters=world_monsters, fence=fence,
            fence_configured=fence_configured,
            external_hold=bool(state.get("jc_suppress") or state.get("combat_external_hold")),
            visible_clear=_visible_clear)
    except Exception as exc:
        _log_once_platform("combat_world_err", f"P8 世界战斗决策不可用：{type(exc).__name__}: {exc}")
        return None
    # 设计文档 P8（V7）：聚怪总开关 group_enemy_enabled 关闭时，「全图世界聚怪把
    # engage 降级为 attack（怪一进范围就直接打）」；开启时才走聚怪站位。
    if (decision.action == "engage"
            and not CONFIG.get("group_enemy_enabled", False)):
        decision = CombatDecision(
            "attack", decision.target_x, decision.reason + "_group_disabled",
            decision.layer, decision.coverage, decision.current_coverage,
            decision.covered)
    state["fullmap_combat_decision"] = {
        "action": decision.action, "target_x": decision.target_x,
        "reason": decision.reason, "layer": decision.layer,
        "coverage": decision.coverage, "current": decision.current_coverage,
    }
    return decision, meta


def _fullmap_combat_motion(state, snap, mm, settings, decided) -> bool:
    """执行已通过的站位/折返/蹲点；所有地面移动复用 walk_to_x 同源边界。"""
    if not decided:
        return False
    decision, meta = decided
    if decision.action == "patrol":
        return False                    # 只约束战斗：拓扑与栏外绳梯继续可用
    loc = getattr(mm, "locator", None) or {}
    wp = loc.get("world_pos")
    graph = _fullmap_get_graph(loc)
    pid = loc.get("platform_id")
    node = graph.nodes.get(int(pid)) if graph is not None and pid is not None else None
    mc = _fullmap_get_motion(mm, state)
    if decision.action == "attack" or (decision.action == "idle"
                                       and decision.layer == "combat"):
        mc.stop()
        _hard_release_move_keys(state, "P8 战斗站位保持")
        return True
    if decision.action not in ("engage", "return", "camp") or decision.target_x is None:
        return False
    if not wp or node is None:
        return False
    target_x = float(decision.target_x)
    # 与 brain 决策、walk_to_x 判到位同源：用连续位置而非 16px 量化 world_pos，
    # 否则「决策判 engage 但走位器认为已到位」会每帧空转走位、永不开打。
    current_x = float(wp[0])
    try:
        _fx = mc._fine_x((float(wp[0]), float(wp[1])))
        if (_fx is not None and math.isfinite(float(_fx))
                and abs(float(_fx) - float(wp[0])) <= 24.0):
            current_x = float(_fx)
    except Exception:
        current_x = float(wp[0])
    tolerance = max(0.0, float(CONFIG.get("combat_arrive_tol_world_px", 18.0)))
    edge_margin = float(CONFIG.get("combat_edge_margin_world_px", 25.0))
    _lo = float(node.x_min) + edge_margin
    _hi = float(node.x_max) - edge_margin
    _eff_target = min(max(target_x, _lo), _hi) if _hi > _lo else target_x
    if abs(_eff_target - current_x) <= tolerance:
        mc.stop()
        state["combat_motion_cooldown_until"] = time.monotonic() + 2.0
        return False
    if decision.action == "engage":
        try:
            from fullmap_combat import WorldRect, preview_teleport_landing
            fence = WorldRect.from_dict(settings.get("combat_fence_world"))
            max_distance = max(1.0, float(CONFIG.get(
                "combat_teleport_max_distance_world_px", 180.0)))
            rx = float((meta.get("realme") or (current_x, 0.0))[0])
            scale = max(1e-6, float(state.get("combat_scale_used")
                                    or CONFIG.get("combat_screen_to_world", 1.0)))
            stand_screen_x = rx + (target_x - current_x) / scale
            dx = rx - stand_screen_x
            delta = (dx, 0.0, abs(dx))

            def _landing_guard(_key, _dx, _dist):
                preview = preview_teleport_landing(
                    current_x, target_x, max_distance,
                    (node.x_min, node.x_max), fence=fence,
                    edge_margin=edge_margin,
                    surface_validator=lambda x: math.isfinite(float(node.surface_y_at(x))))
                state["combat_last_landing"] = {
                    "ok": preview.ok, "x": preview.x, "reason": preview.reason}
                return preview.ok

            if _patrol_teleport_tick(
                    state, delta, (getattr(snap, "seq", None), getattr(mm, "seq", None)),
                    (stand_screen_x, float((meta.get("realme") or (0.0, 0.0))[1])),
                    settings, landing_guard=_landing_guard):
                return True
        except Exception as exc:
            _log_once_platform("combat_tp_err", f"P8 瞬移预演不可用：{type(exc).__name__}: {exc}")
    old_checker = mc.priority_interrupt_checker
    # 聚怪途中不能因“第一只怪刚进攻击圈”就停车；人工/测谎/外部接管仍然最高优先级。
    mc.priority_interrupt_checker = lambda: bool(
        state.get("jc_suppress") or state.get("combat_external_hold"))
    try:
        ok = mc.walk_to_x(
            _eff_target, tolerance=tolerance,
            timeout_sec=float(CONFIG.get("combat_walk_timeout_s", 3.5)),
            platform_bounds=(node.x_min, node.x_max),
            safe_margin=edge_margin,
            speed_scale=0.5, arrive_jitter_px=3.0)
        state["combat_last_walk_ok"] = bool(ok)
    finally:
        mc.priority_interrupt_checker = old_checker
        _hard_release_move_keys(state, "P8 战斗走位收尾")
    _diag(f"[P8] {decision.action} target={_eff_target:.1f} "
          f"coverage={decision.current_coverage}/{decision.coverage} {decision.reason}")
    _end_pos = mc._pos() if hasattr(mc, "_pos") else None
    _moved_px = abs(float(_end_pos[0]) - current_x) if _end_pos is not None else 0.0
    if not ok or _moved_px < 4.0:
        state["combat_motion_cooldown_until"] = time.monotonic() + 2.0
        return False
    return True


def _fullmap_on_rope_now(state, mm) -> bool:
    """2026-12-21：当前是否挂在绳上（宿主 locator.on_rope 或 FSM 宽松判定任一成立）。

    用户口径：在绳子上不需要攻击——要么爬到上面、要么「方向键+跳」脱困，
    交给 FSM 的绳上分流（_plan：方向+跳 → _rope_climb_out 爬顶）处理。
    """
    try:
        loc = getattr(mm, "locator", None) or {}
        if loc.get("on_rope"):
            return True
    except Exception:
        pass
    fsm = state.get("fullmap_fsm") if isinstance(state, dict) else None
    if fsm is not None:
        try:
            return bool(fsm._looks_on_rope())
        except Exception:
            return False
    return False


def _fullmap_priority_interrupt(state) -> bool:
    """巡路执行中是否让行：人工/测谎立即让行；战斗让行与接管同源。

    2026-12-20 审计：原实现直接调裸单帧 _attack_probe——外层还没确认接管
    （需持续命中 ≥ combat_takeover_hold_s）时，内层 walk_to_x 已被单帧命中打断，
    导致边被反复中断拉黑、每秒 PLAN→EXECUTE→攻击优先中断。现在：
    - jc_suppress / combat_external_hold（人工/测谎）→ 立即让行；
    - fullmap_combat_enabled 关闭 → 不让行（没人接手攻击，打断毫无意义）；
    - 外层本帧已确认接管（state["combat_interrupt_ok"]）→ 让行；
    - 走位阻塞期间实时确认：同一探针连续命中 ≥ combat_interrupt_hold_s 才让行，
      单帧抖动不打断走位。
    """
    if state.get("jc_suppress") or state.get("combat_external_hold"):
        return True
    if not bool(CONFIG.get("fullmap_combat_enabled", False)):
        return False
    # 2026-12-21：抓绳/爬绳/危险位移关键阶段与落地保护期内禁止「攻击优先」打断
    # （jc 抑制/人工接管已在上方立即放行；这里只挡攻击让行）。
    _blocked_fn = getattr(_FULLMAP_MOTION, "is_combat_blocked", None)
    if (bool(_blocked_fn()) if callable(_blocked_fn)
            else bool(getattr(_FULLMAP_MOTION, "rope_critical", False))):
        return False
    # 2026-12-21 用户口径：在绳子上不需要攻击（要么爬顶、要么方向键+跳）→ 不让行。
    if state.get("fullmap_on_rope"):
        return False
    if state.get("combat_interrupt_ok"):
        return True
    try:
        has = bool(_attack_probe(
            _snapshot(), state, _minimap_snapshot(), False,
            monster_filter=state.get("combat_probe_filter"),
            filter_key=state.get("combat_probe_filter_key"))[0])
    except Exception:
        return False
    now = time.monotonic()
    if not has:
        state["combat_probe_has_since"] = None
        return False
    hold_s = max(0.0, float(CONFIG.get("combat_interrupt_hold_s", 0.0)))
    if hold_s <= 0.0:
        # 2026-12-20：攻击盒命中即让行（原来要连续 0.35s，走位路过怪常常凑不满）
        state["combat_probe_has_since"] = now
        return True
    since = state.get("combat_probe_has_since")
    if since is None:
        state["combat_probe_has_since"] = now
        return False
    return (now - float(since)) >= hold_s - 1e-9


def _fullmap_air_sample(snap, direction: int, phase: str) -> None:
    """跳抓空中观测采样：独立 CSV，**不进卡尔曼、不改任何按键**。

    空中动力学从未实测过——JUMP_V_MAX/JUMP_A_PUSH 是地面走速套过来的，
    JUMP_VY0/JUMP_G 没有来源；跳跃又是阻塞动作，主 tick 一帧都采不到。
    这个文件用来补齐空中 x(t)/y(t)：pre(决策)→jump(按跳)→air(飞行)→up(按上)
    →attach(抓绳确认)，按时间间隔即可划分单次跳跃。
    """
    pos = _realme_me_pos(snap)
    if pos is None:
        return
    lx = globals().get("_FULLMAP_LOCATOR")
    base = getattr(lx, "csv_path", None) or ""
    if not base:
        return
    path = os.path.join(os.path.dirname(os.path.abspath(base)),
                        "fullmap_air_calib.csv")
    loc = getattr(snap, "locator", None) or {}
    world = loc.get("world_pos") or [None, None]

    def _n(v):
        return "" if v is None else "%.2f" % float(v)

    try:
        need_header = not os.path.exists(path)
        with open(path, "a", encoding="utf-8", newline="") as f:
            if need_header:
                f.write("phase,t,mid,cx,cy,dir,world_x,world_y,filt_x,filt_vx,sat\n")
            f.write("%s,%.3f,%s,%.3f,%.3f,%d,%s,%s,%s,%s,%d\n" % (
                phase, time.monotonic(), str(loc.get("map_id") or ""),
                float(pos[0]), float(pos[1]), int(direction),
                _n(world[0] if len(world) > 0 else None),
                _n(world[1] if len(world) > 1 else None),
                _n(getattr(lx, "x", None)), _n(getattr(lx, "vx", None)),
                1 if _fullmap_dot_saturated(snap) else 0))
    except Exception:
        pass            # 观测写盘失败绝不影响跳抓


def _fullmap_get_motion(mm, state=None):
    """延迟创建 MotionController（driver 绑 kb，位置反馈每次读最新 locator）。

    注意：不能用闭包捕获传入的 mm——那是创建时刻的快照，之后世界坐标一直
    读到同一份旧值，walk_to_x 会误判「角色没动」而卡死。必须每次重新取快照。
    """
    global _FULLMAP_MOTION
    if _FULLMAP_MOTION is None:
        import fullmap_motion as _fm

        def _wp():
            snap = _minimap_snapshot()          # 每帧重新拿最新快照
            ls = getattr(snap, "locator", None) or {}
            w = ls.get("world_pos")
            return (float(w[0]), float(w[1])) if w else None

        def _is_climbing():
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            return bool(ls.get("on_rope"))

        def _platform_id():
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            return ls.get("platform_id")

        def _snapped_pos():
            """宿主 locator 的 snapped_pos（归属平台面上的黄点 y）：29a V5 贴面门槛用。"""
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            return ls.get("snapped_pos")

        def _blocked_pids():
            """宿主「拉黑平台」最新设置里的平台 id 集合（V5 忽略拉黑平台用）。"""
            snap = _minimap_snapshot()
            pids, _lids = _fullmap_selected_blacklist(snap)
            return pids

        def _quantum():
            """小地图量化刻度（世界px/画布px）= 1/world_scale_x；未知返回 0。"""
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            sc = ls.get("world_scale")
            try:
                sx = float(sc[0]) if sc else 0.0
            except (TypeError, ValueError, IndexError):
                return 0.0
            return (1.0 / sx) if sx > 0 else 0.0

        def _fine_x():
            """方案-1：区间卡尔曼连续 x（**面板坐标**，脚本侧 ShadowLocator 才有）。

            宿主 payload 里没有 filt_x，所以必须用脚本自己跑的那份；
            拿不到时退回快照 locator.filt_x（若将来宿主补上）。
            """
            lx = globals().get("_FULLMAP_LOCATOR")
            if lx is not None:
                val = getattr(lx, "x", None)
                if val is not None:
                    return float(val)
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            try:
                fx = ls.get("filt_x")
                return float(fx) if fx is not None else None
            except (TypeError, ValueError):
                return None

        def _fine_vx():
            """方案-1：区间卡尔曼的连续 vx（px/s），空中预判用。"""
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            try:
                vx = ls.get("vx")
                return float(vx) if vx is not None else None
            except (TypeError, ValueError):
                return None

        def _fine_scale():
            """方案-1：面板→世界比例 (sx, sy)，把 filt_x 增量换算成世界 px。"""
            snap = _minimap_snapshot()
            ls = getattr(snap, "locator", None) or {}
            sc = ls.get("world_scale")
            try:
                return (float(sc[0]), float(sc[1])) if sc else None
            except (TypeError, ValueError, IndexError):
                return None

        _ws_last = {"walk": 0.0, "attach": 0.0}   # 补样限频时间戳（walk/attach 两路）

        def _walk_sample(direction, phase="walk"):
            """走位/空中标定补样：动作是阻塞的，主 tick 在这段时间完全采不到样。

            walk 相位：方向来自 MotionController 当前真实按住的键（含占空比松开
            时的 0），进卡尔曼与地面标定 CSV，写盘仍由 25Hz 限频兜住。
            其余相位（pre/jump/air/up/attach）：写 fullmap_air_calib.csv，并用
            calibrate=False 补喂卡尔曼（只推滤波状态、不写地面标定 CSV），
            避免跳抓阻塞期间 filt_x/filt_vx 整段冻结、空中闭环退化成开环。
            两种相位都每拍重新取快照（不能闭包捕获旧 mm），只读、不碰按键。
            2026-12-20：「walk」由 10ms 走位循环逐拍回调、「attach」由 30ms 轮询回调，
            各限到 ~30Hz / 20Hz（与小地图 12~15Hz 观测同量级），避免逐拍读盘与
            追加 CSV 把控制周期拉毛；pre/jump/air/up 是单次标记事件，不限频。
            """
            ph = str(phase)
            now_s = time.monotonic()
            if ph == "walk":
                if now_s - _ws_last["walk"] < 0.03:
                    return
                _ws_last["walk"] = now_s
            elif ph == "attach":
                if now_s - _ws_last["attach"] < 0.05:
                    return
                _ws_last["attach"] = now_s
            snap = _minimap_snapshot()
            if ph != "walk":
                _fullmap_air_sample(snap, int(direction), ph)
                # 空中刷新（2026-12-16）：跳抓是阻塞动作，主 tick 在 air/attach 全程
                # 不跑，_FULLMAP_LOCATOR 一次都不 update，实测 filt_x 在 300ms 内
                # 一字不变（87.70），空中闭环退化成开环。这里用当前帧补喂一次，
                # calibrate=False 只推滤波状态、不写地面标定 CSV。
                # coast=True + direction=0：视频 1:00~1:29 的「按键推力推演」前提是
                # 按键真的产生推力；本游戏空中按键不改变速度（起飞瞬间冻结），
                # 若照常传方向，卡尔曼会多算 31% 位移、filt_x 偏快 → 提前按 Up。
                lx = globals().get("_FULLMAP_LOCATOR")
                pos = _realme_me_pos(snap)
                if lx is not None and pos is not None:
                    try:
                        lx.update(pos[0], pos[1], 0,
                                  _fullmap_dot_saturated(snap), time.monotonic(),
                                  calibrate=False, coast=True)
                    except Exception:
                        pass
                return
            lx = globals().get("_FULLMAP_LOCATOR")
            if lx is None:
                return
            pos = _realme_me_pos(snap)
            if pos is None:
                return
            now = time.monotonic()
            lx.update(pos[0], pos[1], int(direction), _fullmap_dot_saturated(snap),
                      now, meta=_fullmap_csv_meta(getattr(snap, "locator", None)))
            if state is not None:
                # 主 tick 的 dir 区间以上一次采样点为起点，补样后同步推进，
                # 避免同一段移动被重复打标。
                state["fullmap_loc_prev_t"] = now

        _FULLMAP_MOTION = _fm.MotionController(
            _FullmapKbDriver(), _wp, log=_fullmap_log,
            sleep=_interruptible_sleep,
            jump_key=str(CONFIG.get("jump_key") or "c"),
            get_is_climbing=_is_climbing,
            humanize_hold=_human_hold_s,
            get_platform_id=_platform_id,
            get_snapped_pos=_snapped_pos,
            get_blocked_pids=_blocked_pids,
            get_quantum=_quantum,
            get_fine_x=_fine_x, get_fine_vx=_fine_vx,
            get_world_scale=_fine_scale, walk_sampler=_walk_sample)
    if state is not None:
        # 跳抓/跳参专项测试期间禁用「攻击优先中断」，否则走位/跳抓会被主视口怪打断。
        _jump_only = (bool(CONFIG.get("fullmap_jump_test", False))
                      or bool(CONFIG.get("fullmap_jump_param_test", False)))
        _FULLMAP_MOTION.priority_interrupt_checker = (
            (lambda: False) if _jump_only
            else (lambda: _fullmap_priority_interrupt(state)))
    return _FULLMAP_MOTION


# ---- 全图巡路 · 单点跳抓专项测试（fullmap_jump_test）---- #
# 目的：在一个平台上反复「找绳 → 走到起跳点 → 跳抓」，把每次成败与实位偏差
# 写进 outputs/fullmap_jump_test.csv，先把这一个动作跑通，再开其他环节。
_FULLMAP_JUMP_TEST = {"ok": 0, "fail": 0, "on_rope_n": 0, "wait_log_at": 0.0}


def _jump_test_csv_path():
    base = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(base, "..", "fullmap_jump_test.csv"))


def _jump_test_record(platform, rope_x, takeoff_x, pre_x, ok, end_x, note):
    path = _jump_test_csv_path()
    try:
        need_header = not os.path.exists(path)
        with open(path, "a", encoding="utf-8", newline="") as fh:
            if need_header:
                fh.write("ts,platform,rope_x,takeoff_x,pre_x,end_x,ok,note\n")
            fh.write("%.3f,%s,%s,%s,%s,%s,%d,%s\n" % (
                time.time(), "" if platform is None else platform,
                "" if rope_x is None else "%.1f" % float(rope_x),
                "" if takeoff_x is None else "%.1f" % float(takeoff_x),
                "" if pre_x is None else "%.1f" % float(pre_x),
                "" if end_x is None else "%.1f" % float(end_x),
                1 if ok else 0,
                str(note or "").replace(",", "/")))
    except Exception:
        pass


def _jump_test_dismount(mc) -> None:
    """抓住绳后点跳脱绳；连续多次脱不掉时改按 方向+Jump 强脱（朝目标平台内侧，不是下跳）。"""
    st = _FULLMAP_JUMP_TEST
    st["on_rope_n"] = int(st.get("on_rope_n") or 0) + 1
    dkey = None
    jump_down = False
    dir_down = False
    try:
        import fullmap_motion as _fm
        if st["on_rope_n"] > 5:
            st["on_rope_n"] = 0
            dkey = _fm.KEY_RIGHT
            pos = mc._pos()
            bounds = st.get("to_bounds")
            if bounds is not None and pos is not None:
                mid = 0.5 * (float(bounds[0]) + float(bounds[1]))
                dkey = _fm.KEY_RIGHT if mid >= float(pos[0]) else _fm.KEY_LEFT
            log("⚠️ [跳抓测试] 连续在绳上脱不掉，改按 %s+Jump 强脱" % dkey)
            mc.driver.key_down(dkey)
            dir_down = True
            mc.driver.key_down(mc.jump_key)
            jump_down = True
            _interruptible_sleep(0.25)
        else:
            mc.driver.key_down(mc.jump_key)
            jump_down = True
            _interruptible_sleep(0.12)
    except Exception:
        pass
    finally:
        if jump_down:
            try:
                mc.driver.key_up(mc.jump_key)
            except Exception:
                pass
        if dir_down and dkey is not None:
            try:
                mc.driver.key_up(dkey)
            except Exception:
                pass
    _interruptible_sleep(0.9)


def _fullmap_jump_test_step(state, mm, now) -> None:
    """只测跳抓：P{当前平台} 选最近可跳抓边 → 走位 → 跳抓 → 记录 → 重试。"""
    loc = getattr(mm, "locator", None) or {}
    mid = str(loc.get("map_id") or "").strip()
    wp = loc.get("world_pos")
    if not mid or not wp:
        return
    graph = _fullmap_get_graph({"map_id": mid})
    if graph is None:
        return
    mc = _fullmap_get_motion(mm, state)
    st = _FULLMAP_JUMP_TEST

    # 仍在绳上：先脱绳，不重复计成功
    if bool(loc.get("on_rope")):
        _jump_test_dismount(mc)
        return
    st["on_rope_n"] = 0

    try:
        pid = int(loc.get("platform_id")) if loc.get("platform_id") is not None else None
    except (TypeError, ValueError):
        pid = None
    if pid is None:
        if now - float(st.get("wait_log_at") or 0.0) >= 3.0:
            st["wait_log_at"] = now
            log("[跳抓测试] 还没识别到所处平台，等黄点/平台稳定")
        return
    cands = [e for e in graph.edges
             if e.action == "JUMP_GRAB" and e.from_id == pid
             and e.trigger_x is not None]
    if not cands:
        if now - float(st.get("wait_log_at") or 0.0) >= 3.0:
            st["wait_log_at"] = now
            log("[跳抓测试] P%d 上没有悬空绳跳抓边（请站到带绳的平台）" % pid)
        return

    wx = float(wp[0])
    # 起跳点运行时才反解，这里只能按「绳轴离角色最近」挑边
    edge = min(cands, key=lambda e: abs(float(e.trigger_x) - wx))
    node = graph.nodes.get(edge.from_id)
    from_bounds = (node.x_min, node.x_max) if node is not None else None
    pre = mc._pos()
    pre_x = float(pre[0]) if pre is not None else None
    to_node = graph.nodes.get(edge.to_id)
    st["to_bounds"] = ((to_node.x_min, to_node.x_max)
                       if to_node is not None else None)
    log("[跳抓测试] P%d 绳x=%.0f 当前x=%s（起跳点运行时反解）"
        % (pid, float(edge.trigger_x or 0),
           "-" if pre_x is None else "%.0f" % pre_x))
    ok = False
    try:
        ok = bool(mc.execute_edge(edge, from_bounds=from_bounds))
    except Exception as exc:
        log("[跳抓测试] 执行异常：%s: %s" % (type(exc).__name__, exc))
    end = mc._pos()
    end_x = float(end[0]) if end is not None else None
    if ok:
        st["ok"] += 1
        st["on_rope_n"] = 0
    else:
        st["fail"] += 1
    n = st["ok"] + st["fail"]
    off = (end_x - float(edge.trigger_x)) if (
        end_x is not None and edge.trigger_x is not None) else None
    log("[跳抓测试] #%d %s 终点x=%s 距绳轴=%s | 累计 成功%d/共%d (%.0f%%)"
        % (n, "成功" if ok else "失败",
           "-" if end_x is None else "%.0f" % end_x,
           "-" if off is None else "%+.0f" % off,
           st["ok"], n, (100.0 * st["ok"] / n) if n else 0.0))
    _jump_test_record(pid, edge.trigger_x, getattr(mc, "_last_takeoff_x", None),
                      pre_x, ok, end_x, "JUMP_GRAB")
    if not ok:
        # 失败后不复位到构图期的固定起跳点（那会跨过绳轴、把角色送到另一侧，
        # 下一轮必然反向走位）。只在离绳过远时朝绳走回同侧 60px，绝不越绳。
        try:
            cur = mc._pos()
            if cur is not None and edge.trigger_x is not None:
                rope = float(edge.trigger_x)
                off = float(cur[0]) - rope
                if abs(off) > 90.0:
                    tgt = rope + (60.0 if off > 0 else -60.0)
                    mc.walk_to_x(tgt, tolerance=2.0,
                                 platform_bounds=from_bounds, safe_margin=25.0)
        except Exception:
            pass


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


def _jump_param_csv_path():
    base = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(base, "..", "fullmap_jump_param.csv"))


def _jump_param_archive_old():
    """新一轮测试先归档旧 CSV，避免 trial 号重复混段。"""
    path = _jump_param_csv_path()
    if not os.path.exists(path):
        return None
    base, ext = os.path.splitext(path)
    dst = "%s_%s%s" % (base, time.strftime("%Y%m%d_%H%M%S"), ext)
    try:
        os.replace(path, dst)
        return dst
    except OSError:
        return None


def _jump_param_sample(trial, mode, phase, direction):
    """写一行跳参采样（cx/cy 为面板像素，world_x/y 为宿主世界坐标）。"""
    snap = _minimap_snapshot()
    pos = _realme_me_pos(snap)
    if pos is None:
        return
    loc = getattr(snap, "locator", None) or {}
    world = loc.get("world_pos") or [None, None]
    lx = globals().get("_FULLMAP_LOCATOR")

    def _n(v):
        return "" if v is None else "%.2f" % float(v)

    try:
        path = _jump_param_csv_path()
        need_header = not os.path.exists(path)
        with open(path, "a", encoding="utf-8", newline="") as f:
            if need_header:
                f.write("run,trial,mode,phase,t,mid,cx,cy,dir,"
                        "world_x,world_y,filt_x,filt_vx,sat\n")
            f.write("%s,%d,%s,%s,%.3f,%s,%.3f,%.3f,%d,%s,%s,%s,%s,%d\n" % (
                str(_FULLMAP_JUMP_PARAM.get("run_id") or ""),
                int(trial), mode, phase, time.monotonic(),
                str(loc.get("map_id") or ""), float(pos[0]), float(pos[1]),
                int(direction),
                _n(world[0] if len(world) > 0 else None),
                _n(world[1] if len(world) > 1 else None),
                _n(getattr(lx, "x", None)), _n(getattr(lx, "vx", None)),
                1 if _fullmap_dot_saturated(snap) else 0))
    except Exception:
        pass


def _jump_param_cur_x(mc):
    """当前连续世界 x（优先 _fine_x；取不到退回量化位置）。"""
    cur = mc._pos()
    if cur is None:
        return None
    fx = mc._fine_x(cur)
    return float(fx) if fx is not None else float(cur[0])


def _jump_param_run_trial(mc, bounds, trial, mode):
    """执行一次跳跃试验；返回 True=完成 / None=跳过（空间不足或走位失败）。

    小平台自适应：不固定起点；先看当前站位两侧空间，够就直接跳，不够才挪到发射侧，
    走位目标向发射侧前移 _JUMP_PARAM_WALK_OVERSHOOT 抵消按键队列刹车余量。
    """
    import fullmap_motion as _fm
    lo, hi = float(bounds[0]), float(bounds[1])
    margin = _JUMP_PARAM_EDGE_MARGIN
    need = float(_JUMP_PARAM_NEED_PX.get(mode, 0.0))
    width = hi - lo
    if width < 2.0 * margin + 20.0:
        log("[跳参测试] 平台太窄 x[%.0f,%.0f] 宽 %.0f，跳过 %s" % (lo, hi, width, mode))
        return None
    if mode != "vertical" and (width - 2.0 * margin) < need:
        log("[跳参测试] 平台宽 %.0f 不够做 %s（需横向余量 %.0fpx），跳过"
            % (width, mode, need))
        return None
    cur_x = _jump_param_cur_x(mc)
    if cur_x is None:
        log("[跳参测试] 试验 %d 取不到当前位置，跳过" % (trial + 1))
        return None
    if mode != "vertical":
        room_r = hi - cur_x - margin
        room_l = cur_x - lo - margin
        if max(room_r, room_l) < need:
            # 先挪到发射侧边缘，给漂移留空间；目标提前 45px 抵消走位刹车余量
            if room_r >= room_l:
                target = lo + margin + _JUMP_PARAM_WALK_OVERSHOOT
            else:
                target = hi - margin - _JUMP_PARAM_WALK_OVERSHOOT
            target = min(max(target, lo + margin), hi - margin)
            if abs(target - cur_x) > 6.0:
                tmo = max(3.5, abs(target - cur_x) / 80.0 + 1.5)
                log("[跳参测试] 试验 %d 空间不足（右 %.0f/左 %.0f，需 %.0f），先走位 x=%.0f → %.0f"
                    % (trial + 1, room_r, room_l, need, cur_x, target))
                if not mc.walk_to_x(target, tolerance=2.0, timeout_sec=tmo,
                                    platform_bounds=bounds, safe_margin=12.0):
                    log("[跳参测试] 试验 %d 走位到 x=%.0f 失败，跳过 %s"
                        % (trial + 1, target, mode))
                    return None
    jump = mc.jump_key
    dkey = _fm.KEY_RIGHT
    d_sign = 0
    held_dir = False
    hold_s = float(_fm.JUMP_HOLD_S)
    try:
        mc.stop()
        # 等走位余量（按键队列里的刹车）释放：cx 在 0.42s 窗口内变化 <0.1 面板px
        # （约 1.6 世界px）才认为站定；等待期间同步采 pre 基线。
        t_wait0 = time.monotonic()
        win = []
        while time.monotonic() - t_wait0 < 2.0:
            now_s = time.monotonic()
            _jump_param_sample(trial, mode, "pre", 0)
            snap = _minimap_snapshot()
            p = _realme_me_pos(snap)
            if p is not None:
                win.append((now_s, float(p[0])))
                while win and win[0][0] < now_s - 0.42:
                    win.pop(0)
                if len(win) >= 3 and (now_s - win[0][0]) >= 0.36:
                    xs = [w[1] for w in win]
                    if max(xs) - min(xs) < 0.10:
                        break
            time.sleep(0.02)
        for _ in range(5):      # 再补 0.1s 稳定基线
            _jump_param_sample(trial, mode, "pre", 0)
            time.sleep(0.02)
        # 站定后按真实站位重新选方向/核空间
        room = 0.0
        if mode != "vertical":
            cur_x = _jump_param_cur_x(mc)
            if cur_x is None:
                log("[跳参测试] 试验 %d 站定后取不到当前位置，跳过" % (trial + 1))
                return None
            room_r = hi - cur_x - margin
            room_l = cur_x - lo - margin
            if room_r >= room_l:
                d_sign, room = 1, room_r
            else:
                d_sign, room = -1, room_l
            if room < need:
                log("[跳参测试] 试验 %d 空间不足（右 %.0f/左 %.0f，需 %.0f），跳过 %s"
                    % (trial + 1, max(0.0, room_r), max(0.0, room_l), need, mode))
                return None
            dkey = _fm.KEY_RIGHT if d_sign > 0 else _fm.KEY_LEFT
        if mode == "run_dir":
            mc.driver.swap_direction(dkey)
            held_dir = True
            # 空间小时缩短助跑：起步延迟约 0.24s，至少要跑 0.2s 才到匀速
            run_s = max(0.45, min(0.80, 0.50 + (room - need) / 125.0))
            run_until = time.monotonic() + run_s
            while time.monotonic() < run_until:
                _jump_param_sample(trial, mode, "run", d_sign)
                time.sleep(0.02)
        elif mode == "push_dir":
            mc.driver.swap_direction(dkey)
            held_dir = True
        mc.driver.key_down(jump)
        t_jump = time.monotonic()
        _jump_param_sample(trial, mode, "jump", d_sign if held_dir else 0)
        jump_up_at = t_jump + hold_s
        dir_at = t_jump + 0.12      # air_dir：起跳后再按方向
        dir_up_at = t_jump + 0.70   # 落地前后松方向，防冲出平台（三种模式统一）
        end_at = t_jump + 1.60
        released = False
        while True:
            now = time.monotonic()
            if not released and now >= jump_up_at:
                mc.driver.key_up(jump)
                released = True
            if mode == "air_dir" and not held_dir and now >= dir_at:
                mc.driver.swap_direction(dkey)
                held_dir = True
            if mode in ("run_dir", "push_dir", "air_dir") and held_dir and now >= dir_up_at:
                mc.driver.key_up(dkey)
                held_dir = False
            if now >= end_at:
                break
            _jump_param_sample(trial, mode, "air", d_sign if held_dir else 0)
            time.sleep(0.02)
        _jump_param_sample(trial, mode, "end", d_sign if held_dir else 0)
        return True
    finally:
        try:
            mc.driver.key_up(jump)
        except Exception:
            pass
        if held_dir:
            try:
                mc.driver.key_up(dkey)
            except Exception:
                pass
        try:
            mc.stop()
        except Exception:
            pass


def _fullmap_jump_param_test_step(state, mm, now) -> None:
    """只测跳抓反解参数：每 tick 跑一次试验（动作在 _jump_param_run_trial）。"""
    loc = getattr(mm, "locator", None) or {}
    mid = str(loc.get("map_id") or "").strip()
    wp = loc.get("world_pos")
    if not mid or not wp:
        return
    graph = _fullmap_get_graph({"map_id": mid})
    if graph is None:
        return
    st = _FULLMAP_JUMP_PARAM
    if st.get("run_id") is None:
        st["run_id"] = time.strftime("%m%d_%H%M%S")
        old = _jump_param_archive_old()
        if old:
            log("[跳参测试] 旧数据已归档：%s" % old)
    total = len(_FULLMAP_JUMP_PARAM_MODES) * _FULLMAP_JUMP_PARAM_REPEAT
    if st["i"] >= total:
        if not st.get("done_logged"):
            st["done_logged"] = True
            log("[跳参测试] 全部 %d 次结束（完成 %d / 跳过 %d），数据：%s"
                % (total, st["ok"], st["skip"], _jump_param_csv_path()))
        return
    try:
        pid = int(loc.get("platform_id")) if loc.get("platform_id") is not None else None
    except (TypeError, ValueError):
        pid = None
    node = graph.nodes.get(pid) if pid is not None else None
    if node is None:
        lost = st.get("lost_since")
        if lost is None:
            st["lost_since"] = now
            lost = now
        if now - float(lost) >= 2.0:
            st["aborted"] = True
            st["i"] = total
            st["done_logged"] = True
            log("[跳参测试] 平台识别丢失超过 2s，中止本轮（完成 %d / 跳过 %d），数据：%s"
                % (st["ok"], st["skip"], _jump_param_csv_path()))
        elif now - float(st.get("log_at") or 0.0) >= 3.0:
            st["log_at"] = now
            log("[跳参测试] 还没识别到所处平台，等黄点/平台稳定")
        return
    st["lost_since"] = None
    bounds = (float(node.x_min), float(node.x_max))
    mc = _fullmap_get_motion(mm, state)
    i = int(st["i"])
    mode = _FULLMAP_JUMP_PARAM_MODES[i % len(_FULLMAP_JUMP_PARAM_MODES)]
    log("[跳参测试] 试验 %d/%d 模式=%s（平台 P%d x[%.0f,%.0f]）"
        % (i + 1, total, mode, int(pid), bounds[0], bounds[1]))
    try:
        ok = _jump_param_run_trial(mc, bounds, i, mode)
    except Exception as exc:
        log("[跳参测试] 试验 %d 异常：%s: %s" % (i + 1, type(exc).__name__, exc))
        ok = None
    if ok:
        st["ok"] += 1
    else:
        st["skip"] += 1
    st["i"] = i + 1


def _fullmap_selected_platforms(mm):
    """宿主「巡路平台/绳」多选 → 允许的平台 id 列表；空 = 全图。"""
    try:
        settings = getattr(mm, "settings", None) or {}
    except Exception:
        return []
    raw = (settings.get("fullmap_platform_whitelist")
           if isinstance(settings, dict) else None)
    if not isinstance(raw, (list, tuple, set)):
        return []
    out = []
    for value in raw:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return out


def _fullmap_selected_ladders(mm):
    """宿主「巡路平台/绳」多选 → 允许的绳/梯 id 列表；空 = 不限绳梯。"""
    try:
        settings = getattr(mm, "settings", None) or {}
    except Exception:
        return []
    raw = (settings.get("fullmap_ladder_whitelist")
           if isinstance(settings, dict) else None)
    if not isinstance(raw, (list, tuple, set)):
        return []
    out = []
    for value in raw:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return out


def _fullmap_edge_toggles(mm):
    """读取宿主「巡路动作」三项开关：(jump_grab, rope_jump, long_drop)。"""
    try:
        settings = getattr(mm, "settings", None) or {}
    except Exception:
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    return (
        bool(settings.get("fullmap_enable_jump_grab",
                          CONFIG.get("fullmap_enable_jump_grab", True))),
        bool(settings.get("fullmap_enable_rope_jump",
                          CONFIG.get("fullmap_enable_rope_jump", True))),
        bool(settings.get("fullmap_enable_long_drop",
                          CONFIG.get("fullmap_enable_long_drop", True))),
    )


def _fullmap_filter_action_types(graph, allow_jump_grab: bool,
                                 allow_rope_jump: bool,
                                 allow_long_drop: bool):
    """按动作类型总开关过滤 PlatformGraph 的边（委派给 fullmap_p9 模块）。"""
    try:
        from fullmap_p9 import filter_action_types as _p9_filter
        return _p9_filter(graph, allow_jump_grab, allow_rope_jump, allow_long_drop)
    except Exception:
        return graph


def _publish_patrol_path(state, fsm, cur_pid) -> None:
    """把当前规划路径原子写给宿主画布面板（委派给 fullmap_p9 模块）。"""
    try:
        from fullmap_p9 import publish_patrol_path as _p9_pub
        _p9_pub(state, fsm, cur_pid, os.path.dirname(_MINIMAP_DEMAND_PATH),
                log_fn=_fullmap_log)
    except Exception:
        pass


def _fullmap_log(msg: str) -> None:
    """全图巡路分级日志：默认过滤高频子步调试日志（· [ / [全图·阶段] / [P9·状态]），
    保留到达、闭环校验、战斗接管、恢复、告警与异常；设 fullmap_verbose_log=True 可全量输出。"""
    if not msg:
        return
    if not bool(CONFIG.get("fullmap_verbose_log", False)):
        s = str(msg)
        if (s.startswith("· [")
                or s.startswith("[全图·阶段] ")
                or s.startswith("[P9·状态] ")):
            return
    log(msg)


def _fullmap_get_p9(state):
    """获取或延迟初始化 P9Coordinator（BotState + DetectionGeneration + LootPlanner）。"""
    p9 = state.get("fullmap_p9")
    if p9 is not None:
        return p9
    try:
        from fullmap_p9 import P9Coordinator
        p9 = P9Coordinator(
            pickup_radius_px=float(CONFIG.get("fullmap_loot_radius_px", 40.0)),
            drop_ttl_s=float(CONFIG.get("fullmap_loot_ttl_s", 6.0)),
            max_loot_attempts=int(CONFIG.get("fullmap_loot_max_attempts", 2)),
            attack_priority_px=float(CONFIG.get("fullmap_loot_attack_priority_px", 90.0)),
            log=_fullmap_log,
        )
        state["fullmap_p9"] = p9
        return p9
    except Exception:
        return None


def _fullmap_autopilot_step(state, mm, now):
    """P3：八阶段 PatrolPhase + V4 每帧五步流水线（支持非阻塞动作执行）。"""
    loc = getattr(mm, "locator", None) or {}
    if not loc:
        # 跨进程读 locator 偶发拿到空字典（管道抖动）。若把空 dict 当"换图"，
        # 会每几秒重置一次 FSM/visited/边失败，角色原地不动直到看门狗停机
        # （实测 14:15:31~14:17:30 冻结 120s 后被 watchdog 杀掉）。
        _log_once_platform(
            "fullmap_loc_empty",
            "[全图·定位] locator 读空（跨进程抖动），沿用上次状态不重置")
        return
    if loc.get("generation") is not None:
        try:
            state["fullmap_generation"] = int(loc.get("generation"))
        except (TypeError, ValueError):
            pass
    # 巡路平台/绳多选（宿主「巡路平台/绳」下拉）：每帧随 settings 更新，空 = 全图
    _wl_pids = _fullmap_selected_platforms(mm)
    _wl_lids = _fullmap_selected_ladders(mm)
    state["fullmap_platform_whitelist"] = _wl_pids
    state["fullmap_ladder_whitelist"] = _wl_lids
    # 拉黑平台/绳子（宿主「拉黑平台」下拉）：
    #   平台 → 只排除出巡路目标池（不删拓扑、路径仍可路过）；
    #   绳/梯 → 从拓扑剔除（不抓不爬）
    _blk_pids, _blk_lids = _fullmap_selected_blacklist(mm)
    state["fullmap_platform_blocked"] = sorted(_blk_pids)
    wp = loc.get("world_pos")
    mid = str(loc.get("map_id") or "").strip()
    if not mid:
        mid = str(state.get("fullmap_graph_mid") or "").strip()
    if not mid:
        return
    _p9 = _fullmap_get_p9(state)
    if _p9 is not None:
        state["fullmap_generation"] = _p9.sync_generation(mid, state.get("fullmap_generation"))
    _base_graph = _fullmap_get_graph({"map_id": mid})
    graph = _fullmap_filtered_graph(_base_graph, _blk_lids)
    if graph is None:
        return
    # 若勾选了特定平台或绳子，进一步构建受限子图（按所选平台与绳子严格规划）
    _wl_sig = (tuple(sorted(set(_wl_pids))), tuple(sorted(set(_wl_lids))))
    if _wl_sig[0] or _wl_sig[1]:
        _sub_key = (id(graph), _wl_sig)
        _cached_sub = state.get("_fullmap_wl_sub_cache")
        if _cached_sub and _cached_sub[0] == _sub_key:
            graph = _cached_sub[1]
        else:
            if hasattr(graph, "filter_subgraph"):
                graph = graph.filter_subgraph(_wl_sig[0], _wl_sig[1])
            state["_fullmap_wl_sub_cache"] = (_sub_key, graph)
            if hasattr(_base_graph, "check_closed_loop"):
                _loop = _base_graph.check_closed_loop(_wl_sig[0], _wl_sig[1])
                log("[全图·闭环校验] %s（平台=%s 绳=%s）" % (
                    "可以闭环" if _loop.get("ok") else str(_loop.get("reason") or "巡路无法闭环"),
                    ",".join("P%d" % p for p in _wl_sig[0]) or "全部",
                    ",".join("R%d" % l for l in _wl_sig[1]) or "全部"))
    _edge_toggles = _fullmap_edge_toggles(mm)
    if not all(_edge_toggles):
        _et_key = (id(graph), _edge_toggles)
        _cached_et = state.get("_fullmap_et_sub_cache")
        if _cached_et and _cached_et[0] == _et_key:
            graph = _cached_et[1]
        else:
            graph = _fullmap_filter_action_types(graph, *_edge_toggles)
            state["_fullmap_et_sub_cache"] = (_et_key, graph)
    _blk_sig = (tuple(sorted(_blk_lids)), _wl_sig, _edge_toggles)
    if (state.get("fullmap_graph_mid") != mid
            or state.get("fullmap_graph_blk") != _blk_sig):
        _old_fsm = state.get("fullmap_fsm")
        if _old_fsm is not None and hasattr(_old_fsm, "cancel_async"):
            _old_fsm.cancel_async()
        state["fullmap_graph_mid"] = mid
        state["fullmap_graph_blk"] = _blk_sig
        state["fullmap_fsm"] = None
        state["fullmap_visited"] = set()
        state["fullmap_edge_fail"] = {}
        state["fullmap_exec"] = None
        state["fullmap_combat_yield"] = False
        if _blk_lids:
            log("[全图·拓扑] 拉黑绳/梯=%s → 剩余平台=%d 边=%d"
                % (sorted(_blk_lids), len(graph.nodes), len(graph.edges)))
    _pids_sig = tuple(sorted(_blk_pids))
    if state.get("fullmap_blocked_pids_logged") != _pids_sig:
        state["fullmap_blocked_pids_logged"] = _pids_sig
        if _pids_sig:
            log("[全图·巡路] 拉黑平台=%s：不作为巡路目标（路径可路过）"
                % ",".join("P%d" % p for p in _pids_sig))

    mc = _fullmap_get_motion(mm, state)
    fsm = state.get("fullmap_fsm")
    if fsm is None or fsm.graph is not graph:
        try:
            mc.graph = graph      # motion 侧同步过滤后的拓扑（绳界/脱困用）
        except Exception:
            pass
        import fullmap_motion as _fm
        fsm = _fm.PlatformPatrolFSM(
            graph, mc, log=_fullmap_log,
            verify_window=float(CONFIG.get("fullmap_verify_window", 0.30)),
            verify_y_tol=float(CONFIG.get("fullmap_verify_y_tol", 60.0)),
            dwell_sampler=lambda: _rand_s(CONFIG.get("fullmap_dwell_s", (3.0, 8.0))),
            get_explicit_target=lambda: state.get("fullmap_target_pid"),
            get_target_pids=lambda: state.get("fullmap_platform_whitelist") or [],
            get_blocked_pids=lambda: state.get("fullmap_platform_blocked") or [],
            dynamic_threshold=int(CONFIG.get("fullmap_dynamic_node_threshold", 6)),
            dynamic_retry_s=float(CONFIG.get("fullmap_dynamic_retry_s", 600.0)),
            dwell_point_mode=str(CONFIG.get("fullmap_dwell_point_mode", "arrival_bias")),
            dwell_bias_forward=CONFIG.get("fullmap_dwell_bias_forward_px", (10.0, 40.0)),
            dwell_lookahead_gap=CONFIG.get("fullmap_dwell_lookahead_gap_px", (15.0, 40.0)),
            dwell_danger_radius=float(CONFIG.get("fullmap_dwell_danger_radius_px", 18.0)),
            dwell_repeat_shift=float(CONFIG.get("fullmap_dwell_repeat_shift_px", 20.0)),
            dwell_stay_prob=float(CONFIG.get("fullmap_dwell_stay_prob", 0.30)),
            roam_prob=float(CONFIG.get("fullmap_roam_prob", 0.25)),
            interrupt_observe_s=CONFIG.get("fullmap_interrupt_observe_s", (0.0, 0.0)),
            non_blocking=bool(CONFIG.get("fullmap_non_blocking_motion", True)))
        state["fullmap_fsm"] = fsm
        state["fullmap_visited"] = fsm.visited
        state["fullmap_edge_fail"] = fsm.failures
        log("[全图·五步] 黄点锁位 → 平台追踪 → 抓绳爬层 → 跳跃重算 → 特殊接管")

    # OBSERVE 允许黄点/平台暂时未知，由状态机明确进 RECOVER，而不是静默 return。
    observation = {
        "platform_id": loc.get("platform_id") if wp else None,
        "world_pos": wp,
        "snapped_pos": loc.get("snapped_pos"),
        "filt_x": loc.get("filt_x"),
        "vx": loc.get("vx"),
        "on_rope": bool(loc.get("on_rope")),
        "map_id": mid,
    }
    try:
        phase = fsm.tick(observation)
    finally:
        # 非阻塞后台动作仍在执行时不得强抬方向键；动作结束或切入 VERIFY/RECOVER 时立即松键。
        if not (hasattr(fsm, "is_executing_async") and fsm.is_executing_async()):
            _hard_release_move_keys(state, "全图巡路阶段收尾")
    _publish_patrol_path(state, fsm, observation.get("platform_id"))
    state["fullmap_phase"] = phase.value
    state["fullmap_visited"] = fsm.visited
    state["fullmap_edge_fail"] = fsm.failures
    pending = fsm.pending
    state["fullmap_exec"] = ({
        "to": pending.get("to"), "at": pending.get("verify_started"),
        "key": pending.get("key"), "execute_ok": pending.get("execute_ok"),
    } if pending else None)
    # 阶段停滞探针已移到 _patrol_tick 尾部：放在这里会被战斗让行分支的早期 return 跳过。


def _patrol_tick(state, snap, mm, settings) -> None:
    """全图巡路 · 阶段1：影子定位（只观察，不注入任何按键）。"""
    global _FULLMAP_LOCATOR, _FULLMAP_LAST_LOG, _FULLMAP_LAST_LOG_KEY, _FULLMAP_STAT_AT

    # 旧版每帧开头无条件 _release_inputs：会把战斗接管的攻击键每帧抬起、attack_lock
    # 也被清空（出招变成按一下→松→愣 120~320ms→再按）。autopilot 模式下动作收尾已由
    # _fullmap_autopilot_step 的 _hard_release_move_keys 兜底，攻击态由攻击循环自己管，
    # 这里只在「影子态」或「刚切入巡路的第一帧」释放一次兜底。
    if (not bool(CONFIG.get("fullmap_autopilot", False))
            or not state.get("patrol_inputs_cleared")):
        _release_inputs(state, "全图巡路阶段1：影子定位")
        state["patrol_inputs_cleared"] = True
    if not bool(CONFIG.get("fullmap_shadow", True)) or ShadowLocator is None:
        _log_once_platform(
            "patrol_stub",
            "全图巡路：影子模块未启用/不可用，脚本保持松键待机。")
        return

    now = time.monotonic()
    loc = getattr(mm, "locator", None) or {}
    mid = str(loc.get("map_id") or "").strip()
    if not mid:
        # 读到空 map_id 不能当成"换到无图"：否则标定步/统计每几秒重置一次
        # （实测 14:14~14:17 出现 20 条 "40000 → -" 抖动）。
        mid = str(state.get("fullmap_calibration_mid") or "").strip()
    if state.get("fullmap_calibration_mid") != mid:
        previous_mid = state.get("fullmap_calibration_mid")
        state["fullmap_calibration_mid"] = mid
        state["fullmap_dir_win"] = None
        state["fullmap_loc_prev_t"] = None
        state["fullmap_miss"] = 0
        if _FULLMAP_LOCATOR is not None:
            _FULLMAP_LOCATOR.reset_map_calibration()
            _FULLMAP_STAT_AT = now
            log("[全图·标定] 换图重置：%s → %s" % (
                str(previous_mid or "-"), str(mid or "-")))
    # 标定步先推进：即使这帧小地图丢了也要按时松键，不能一直按着方向键
    walk_dir = 0
    _walk = state.get("fullmap_walk")
    if (bool(CONFIG.get("fullmap_calib_walk", True))
            and not (isinstance(_walk, dict) and _walk.get("done"))):
        walk_dir = _fullmap_calib_walk_tick(state, now)
    elif state.get("fullmap_walk") is None:
        # 标定步默认关闭（默认沿用 fullmap_calib.csv 的历史样本），
        # 只提示一次，避免每次开脚本都白走 32 秒。
        # checked/skipped：跳过时直接标成「已检」，否则下面的有效性自检会把
        # 空 xspan 当成「横向极差 0.00 → 无效」误报一条。
        state["fullmap_walk"] = {"i": 0, "done": True, "key": None,
                                 "checked": True, "skipped": True}
        _log_once_platform(
            "fullmap_calib_skip",
            "[全图·标定] 已跳过标定步（沿用已有标定数据 %s）"
            % (CONFIG.get("fullmap_calib_csv") or "-"))

    pos = _realme_me_pos(mm)
    if pos is None:
        misses = int(state.get("fullmap_miss", 0) or 0) + 1
        state["fullmap_miss"] = misses
        # 找不到黄点时也要输出自动框，否则无法区分「框没找到」与「框内没黄点」。
        hz = max(0.2, float(CONFIG.get("fullmap_log_hz", 1.0) or 1.0))
        if now - _FULLMAP_LAST_LOG >= 1.0 / hz:
            _FULLMAP_LAST_LOG = now
            loc = getattr(mm, "locator", None) or {}
            key = ("lost", str(loc.get("auto") or "None"),
                   str(loc.get("canvas") or "None"),
                   str(loc.get("reason") or "-"))
            # 连续丢失且框/原因无变化时不重复刷日志
            if key != _FULLMAP_LAST_LOG_KEY:
                _FULLMAP_LAST_LOG_KEY = key
                _diag("[全图·影子] panel=%s canvas=%s reason=%s | 黄菱形丢失（连续%d帧）" % (
                    loc.get("auto") or "None", loc.get("canvas") or "None",
                    str(loc.get("reason") or "-"), misses))
        return
    state["fullmap_miss"] = 0

    if _FULLMAP_LOCATOR is None:
        csv_path = None
        name = str(CONFIG.get("fullmap_calib_csv") or "").strip()
        if name:
            base = os.path.normpath(os.path.join(
                os.path.dirname(os.path.abspath(__file__)), ".."))
            csv_path = os.path.join(base, name)
        _FULLMAP_LOCATOR = ShadowLocator(CONFIG, csv_path)

    # 巡路期间方向由运动层按键决定。注意采样时机：fsm.tick() 里的动作是阻塞的，
    # 每个动作收尾都会松键（_hard_release_move_keys 再兜一次底），所以"本帧采样瞬间"
    # driver 永远是空手；必须取「上一次采样到本次采样」这段区间内实际按住的方向，
    # 否则标定 CSV 的 dir 恒为 0（2026-12-15 实测 97% 是 0，push 段 0 样本）。
    _mcdrv = getattr(globals().get("_FULLMAP_MOTION"), "driver", None)
    _mcdir = 0
    _prev_t = state.get("fullmap_loc_prev_t")
    if _mcdrv is not None:
        if _prev_t and hasattr(_mcdrv, "direction_since"):
            _mcdir = int(_mcdrv.direction_since(float(_prev_t), now) or 0)
        if not _mcdir:
            _mcdir = int(getattr(_mcdrv, "direction", 0) or 0)
    state["fullmap_loc_prev_t"] = now
    direction = walk_dir or _mcdir or (direction_from_state(state) if direction_from_state else 0)
    _walk = state.get("fullmap_walk")
    _walking = isinstance(_walk, dict) and not _walk.get("done")
    if direction == 0 and not _walking:
        # 只有人手动走的时候才用位移反推方向；标定步期间方向以按键为准，
        # 否则减速段会被反推成"还在走"，把 dir 标签污染掉。
        win = state.get("fullmap_dir_win")
        if not isinstance(win, tuple):
            state["fullmap_dir_win"] = (now, float(pos[0]))
        elif now - float(win[0]) >= 0.2:
            if abs(float(pos[0]) - float(win[1])) >= 0.5:
                direction = 1 if float(pos[0]) > float(win[1]) else -1
            state["fullmap_dir_win"] = (now, float(pos[0]))
    sat = _fullmap_dot_saturated(mm)
    # 伪代码 §12：把宿主定位诊断一起写进 CSV（缺字段留空，不臆造 0）。
    _meta = _fullmap_csv_meta(loc)
    res = _FULLMAP_LOCATOR.update(pos[0], pos[1], direction, sat, now, meta=_meta)

    # 标定有效性自检：记录本轮横向极差，走完判一次（净位移会被往返抵消，
    # 所以用 max-min 而不是首尾差）
    _wst = state.get("fullmap_walk")
    if isinstance(_wst, dict):
        _x = float(pos[0])
        if not _wst.get("done"):
            span = _wst.get("xspan")
            if not isinstance(span, list) or len(span) != 2:
                _wst["xspan"] = [_x, _x]
            else:
                span[0] = min(span[0], _x)
                span[1] = max(span[1], _x)
        elif not _wst.get("checked"):
            _wst["checked"] = True
            span = _wst.get("xspan") or [_x, _x]
            width = float(span[1]) - float(span[0])
            if width < 3.0:
                log("[全图·标定] 无效：横向极差仅 %.2f 小地图像素（<3），角色没被推动。"
                    "请换开阔平地、确认串口到目标机可用后，重启脚本重试" % width)
            else:
                log("[全图·标定] 有效：横向极差 %.2f 小地图像素，样本已写入 %s" % (
                    width, str(CONFIG.get("fullmap_calib_csv") or "-")))

    hz = max(0.2, float(CONFIG.get("fullmap_log_hz", 1.0) or 1.0))
    if now - _FULLMAP_LAST_LOG >= 1.0 / hz:
        _FULLMAP_LAST_LOG = now
        loc = getattr(mm, "locator", None) or {}
        wp = loc.get("world_pos")
        if isinstance(wp, (list, tuple)) and len(wp) >= 2:
            world_s = "(%+.1f,%+.1f)" % (float(wp[0]), float(wp[1]))
        else:
            world_s = "None"
        plat = loc.get("platform")
        pid = loc.get("platform_id")
        _parts = []
        if isinstance(plat, dict):
            _parts.append("#%d u=%.2f" % (
                int(plat.get("index", -1)), float(plat.get("u", 0.0))))
        if isinstance(pid, int) or (pid is not None and str(pid).isdigit()):
            _parts.append("P%d" % int(pid))          # 拓扑平台 id（A* 起点）
        plat_s = " ".join(_parts) if _parts else "-"
        # 变化门控：位置/平台/框/匹配状态都没变就不写日志（静止不再刷屏）。
        # filt_x/vx 微抖不参与判定，仅在门控放行时随行打印。
        _dot_key = (int(res["cx"]), int(res["cy"]))
        _rope = 1 if loc.get("on_rope") else 0
        _key = ("ok", str(loc.get("auto") or "None"),
                str(loc.get("canvas") or "None"),
                str(loc.get("map_id") or "-"), world_s,
                str(loc.get("world_reason") or "-"),
                int(bool(loc.get("world_matched_x"))),
                int(bool(loc.get("world_matched_y"))),
                round(float(loc.get("world_match_score", 0.0) or 0.0), 2),
                plat_s, 1 if res["sat"] else 0,
                str(loc.get("edge") or "-"), _dot_key, int(res["dir"]), _rope)
        if _key != _FULLMAP_LAST_LOG_KEY:
            _FULLMAP_LAST_LOG_KEY = _key
            _diag("[全图·影子] panel=%s d=%s | canvas=%s d=%s | map=%s world=%s %s "
                "off=%s match=%d/%d score=%.3f | plat=%s | sat=%d(%s) rope=%d | "
                "dot=(%.1f,%.1f) filt_x=%.1f vx=%+.1f %s dir=%+d" % (
                    loc.get("auto") or "None",
                    loc.get("delta") or "None",
                    loc.get("canvas") or "None",
                    loc.get("canvas_delta") or "None",
                    str(loc.get("map_id") or "-"), world_s,
                    str(loc.get("world_reason") or "-"),
                    loc.get("world_offset") or "None",
                    int(bool(loc.get("world_matched_x"))),
                    int(bool(loc.get("world_matched_y"))),
                    float(loc.get("world_match_score", 0.0) or 0.0),
                    plat_s,
                    1 if res["sat"] else 0,
                    str(loc.get("edge") or "-"), _rope,
                    res["cx"], res["cy"], res["filt_x"], res["vx"],
                    str(res["flag"]), int(res["dir"])))

    # 阶段2：只读对照汇总（默认 10s 一行），用来判断区间卡尔曼是否值得进决策
    stat_s = max(1.0, float(CONFIG.get("fullmap_stat_s", 10.0) or 10.0))
    if _FULLMAP_STAT_AT <= 0.0:
        _FULLMAP_STAT_AT = now          # 首帧只记基准，避免 monotonic 起点直接触发
    elif now - _FULLMAP_STAT_AT >= stat_s:
        _FULLMAP_STAT_AT = now
        st = _FULLMAP_LOCATOR.stats()
        _diag("[全图·对照] %d 帧 / %.0fs / %.1fHz | |filt-raw| p50=%.2f p90=%.2f "
            "p99=%.2f max=%.2f | clamp=%d in_interval=%d reanchor=%d sat=%d | "
            "松键过冲=%.2fpx" % (
                st["n"], st["dur"], st["hz"], st["p50"], st["p90"], st["p99"],
                st["max"], st["clamp"], st["in_interval"], st["reanchor"],
                st["sat"], st["overshoot"]))

    # 跳抓反解参数测试：只做「原地跳 / 方向+跳 / 助跑跳 / 空中按方向」四类跳跃采样。
    if (bool(CONFIG.get("fullmap_jump_param_test", False))
            and bool(CONFIG.get("fullmap_autopilot", False)) and not _walking):
        try:
            _fullmap_jump_param_test_step(state, mm, now)
        except Exception as exc:
            _log_once_platform(
                "fullmap_jump_param_test_err",
                "[跳参测试] 异常：%s: %s" % (type(exc).__name__, exc))
        return

    # 单点跳抓专项测试：只做「找绳 → 走位 → 跳抓 → 记录」，其余环节全部跳过。
    if (bool(CONFIG.get("fullmap_jump_test", False))
            and bool(CONFIG.get("fullmap_autopilot", False)) and not _walking):
        try:
            _fullmap_jump_test_step(state, mm, now)
        except Exception as exc:
            _log_once_platform(
                "fullmap_jump_test_err",
                "[跳抓测试] 异常：%s: %s" % (type(exc).__name__, exc))
        return

    # P3 特殊接管 + P8 三层护栏：先形成决策，再决定攻击、聚怪或交还拓扑巡路。
    if bool(CONFIG.get("fullmap_autopilot", False)) and not _walking:
        _combat_takeover = False
        # 2026-12-21 用户口径：在绳子上或跳抓/抓绳关键期不需要攻击——
        # 绳上与跳抓期间不接管战斗；正在战斗接管中则立刻松攻击键并交还巡路。
        _rope_now = _fullmap_on_rope_now(state, mm)
        _blocked_fn = getattr(_FULLMAP_MOTION, "is_combat_blocked", None)
        _rope_critical_now = (
            bool(_blocked_fn()) if callable(_blocked_fn)
            else bool(getattr(_FULLMAP_MOTION, "rope_critical", False)))
        _rope_or_grabbing = bool(_rope_now or _rope_critical_now)
        state["fullmap_on_rope"] = bool(_rope_now)
        # 战斗接管默认关闭（fullmap_combat_enabled=False）：只推进拓扑巡路。
        if bool(CONFIG.get("fullmap_combat_enabled", False)):
            state["combat_interrupt_ok"] = False
            try:
                if _rope_or_grabbing:
                    # 绳上/跳抓期间不攻击，但仍持续追踪并回显主角色框，避免锚点过期或预览框消失
                    if snap is not None:
                        try:
                            _rthr = float(CONFIG.get("realme_attack_min_conf", 0.25))
                            _rtruth = _outer_class_dets(snap, REALME, _rthr)
                            _rtruth = _realme_prior_filter(state, snap, _rtruth, mm)
                            _update_facing_arbiter(state, _rtruth, getattr(snap, "seq", None))
                            _rsrc, _rbox, _rwhy, _rused = _realme_resolve(
                                state, snap, _rtruth, _rthr, mm, False)
                            if _rused and _rtruth:
                                _rbest = max(_rtruth, key=lambda d: float(getattr(d, "conf", 0.0)))
                                _remember_realme(state, _rbest, mm, False)
                                state["realme_last_truth_at"] = float(now)
                        except Exception:
                            pass
                    _z_release(state, "绳上/跳抓关键期不攻击")
                    if state.get("fullmap_combat_yield"):
                        log("[全图·五步] 在绳上/跳抓中：不攻击，交还巡路")
                        state["fullmap_combat_yield"] = False
                        state["combat_yield_since"] = None
                        state["atk_mouse_seeded"] = False
                        state["atk_mouse_target"] = None
                        try:
                            _fsm = state.get("fullmap_fsm")
                            if _fsm is not None:
                                _fsm.note_combat_end()
                        except Exception:
                            pass
                    decided = None
                    has = False
                    why, mbox, rbox, _detail = "绳上/跳抓关键期不攻击", None, None, None
                    decision = None
                else:
                    decided = _fullmap_combat_decide(state, snap, mm, settings, now)
                    has, why, mbox, rbox, _detail = _attack_probe(
                        snap, state, mm, False,
                        monster_filter=state.get("combat_probe_filter"),
                        filter_key=state.get("combat_probe_filter_key"))
                    decision = decided[0] if decided else None
                    _meta_dec = decided[1] if (decided and len(decided) > 1 and isinstance(decided[1], dict)) else {}
                    _stale_realme_blocked = False
                    if "truth" in _meta_dec:
                        if _meta_dec["truth"]:
                            state["realme_last_truth_at"] = float(now)
                        elif (has and not state.get("fullmap_combat_yield")
                              and (float(now) - float(state.get("realme_last_truth_at") or 0.0) > 0.80)):
                            # realme 超过 0.8s 无真值（仅剩过期记忆框）时不新发起攻击接管，避免原地空挥
                            has = False
                            _stale_realme_blocked = True
                    _raw_m = int(_meta_dec.get("raw_monsters") or 0)
                    if (_raw_m > 0 and not has
                            and float(now) - float(state.get("fullmap_no_atk_log_at") or 0.0) >= 2.5):
                        state["fullmap_no_atk_log_at"] = float(now)
                        _why_na = ("realme记忆框过期(>0.8s)" if _stale_realme_blocked
                                   else (str(why or "无怪进攻击范围")))
                        _diag("[全图·未攻] 检出怪=%d 但未攻击（%s｜truth=%s）" % (
                            _raw_m, _why_na, _meta_dec.get("truth")))
                if has:
                    if state.get("combat_has_since") is None:
                        state["combat_has_since"] = float(now)
                    state["combat_clear_since"] = None
                else:
                    if state.get("combat_clear_since") is None:
                        state["combat_clear_since"] = float(now)
                    state["combat_has_since"] = None
                _hold_s = max(0.0, float(CONFIG.get("combat_takeover_hold_s", 0.0)))
                _clear_s = max(0.0, float(CONFIG.get("combat_release_clear_s", 0.25)))
                _has_since = state.get("combat_has_since")
                _has_held = (bool(has) and _has_since is not None
                             and float(now) - float(_has_since) >= _hold_s - 1e-9)
                _has_ready = bool(has) and (bool(state.get("fullmap_combat_yield"))
                                            or _has_held)
                _clear_since = state.get("combat_clear_since")
                _clear_for = (float(now) - float(_clear_since)
                              if _clear_since is not None else 0.0)
                # 无目标时：attack / idle(combat) / 无怪的 camp、return 都不算战斗接管，直接交还巡路。
                _no_world_mobs = not bool(state.get("combat_world_monsters"))
                _idle_no_target = bool(
                    decision is not None and not has
                    and (decision.action == "attack"
                         or (decision.action == "idle"
                             and decision.layer == "combat")
                         or (decision.action in ("camp", "return")
                             and _no_world_mobs)))
                if _idle_no_target:
                    _log_once_platform(
                        "fullmap_combat_attack_idle",
                        "[全图·五步] 决策=%s 但无攻击目标，交还巡路" % decision.action)
                _yield_since = state.get("combat_yield_since")
                _yield_max = max(1.0, float(CONFIG.get("combat_yield_max_s", 20.0)))
                if (bool(state.get("fullmap_combat_yield")) and not has
                        and _yield_since is not None
                        and float(now) - float(_yield_since) >= _yield_max):
                    log("[全图·五步] 战斗接管超过 %.0fs 仍无攻击目标，强制交还巡路"
                        % _yield_max)
                    _z_release(state, "战斗接管超时强制松攻击键")
                    try:
                        _fsm = state.get("fullmap_fsm")
                        if _fsm is not None:
                            _fsm.note_combat_end()
                    except Exception:
                        pass
                    _brain = state.get("combat_brain")
                    if _brain is not None:
                        _brain.return_target = None
                        _brain.empty_since = None
                    state["fullmap_combat_yield"] = False
                    state["combat_yield_since"] = None
                    state["combat_motion_cooldown_until"] = float(now) + 4.0
                    state["atk_mouse_seeded"] = False
                    state["atk_mouse_target"] = None
                    state["combat_clear_since"] = float(now)
                    decided = None
                    decision = None
                state["combat_interrupt_ok"] = bool(_has_ready)
                if decision is not None and decision.layer == "external":
                    mc = _fullmap_get_motion(mm, state)
                    mc.stop()
                    _release_inputs(state, "P8 人工/外部接管优先")
                    _combat_takeover = True
                # engage 表示当前虽能打到边缘怪，但最大覆盖站位更优；先居中再开打。
                elif _has_ready and (decision is None or decision.action != "engage"):
                    mc = _fullmap_get_motion(mm, state)
                    mc.stop()
                    if not state.get("fullmap_combat_yield"):
                        _diag("[全图·五步] 特殊接管：攻击优先，暂停巡路")
                        state["combat_yield_since"] = float(now)
                        try:
                            _fsm = state.get("fullmap_fsm")
                            if _fsm is not None:
                                _fsm.note_combat_start()
                        except Exception:
                            pass
                    state["fullmap_combat_yield"] = True
                    _attack_cycle(state, why, snap, mbox, rbox)
                    _combat_takeover = True
                # 只有真正需要战斗移动（engage/return/camp）且未处冷却时才取消巡路并走 _fullmap_combat_motion；
                # decision.action == "patrol" 绝不可调用 cancel_async() 误杀后台巡路线程！
                elif (decided and decision is not None
                      and decision.action in ("engage", "return", "camp")
                      and not _idle_no_target
                      and float(now) >= float(state.get("combat_motion_cooldown_until") or 0.0)):
                    _z_release(state, "战斗走位先松攻击键")
                    _fsm_pre = state.get("fullmap_fsm")
                    if _fsm_pre is not None and hasattr(_fsm_pre, "cancel_async"):
                        _fsm_pre.cancel_async()
                    if _fullmap_combat_motion(state, snap, mm, settings, decided):
                        if not state.get("fullmap_combat_yield"):
                            state["combat_yield_since"] = float(now)
                            try:
                                _fsm = state.get("fullmap_fsm")
                                if _fsm is not None:
                                    _fsm.note_combat_start()
                            except Exception:
                                pass
                        state["fullmap_combat_yield"] = True
                        _combat_takeover = True
                    else:
                        if _clear_for < _clear_s - 1e-9:
                            _combat_takeover = bool(state.get("fullmap_combat_yield"))
                        else:
                            if state.get("fullmap_combat_yield"):
                                _diag("[全图·五步] 攻击/聚怪接管结束：按最新黄点重算")
                                try:
                                    _fsm = state.get("fullmap_fsm")
                                    if _fsm is not None:
                                        _fsm.note_combat_end()
                                except Exception:
                                    pass
                            state["fullmap_combat_yield"] = False
                            state["combat_yield_since"] = None
                            state["atk_mouse_seeded"] = False
                            state["atk_mouse_target"] = None
                else:
                    # 攻击范围无怪：立刻松开攻击键（绝不带着按住的攻击键原地空挥）
                    _z_release(state, "攻击范围无怪")
                    if _clear_for < _clear_s - 1e-9:
                        _combat_takeover = bool(state.get("fullmap_combat_yield"))
                    else:
                        if state.get("fullmap_combat_yield"):
                            _diag("[全图·五步] 攻击/聚怪接管结束：按最新黄点重算")
                            try:
                                _fsm = state.get("fullmap_fsm")
                                if _fsm is not None:
                                    _fsm.note_combat_end()
                            except Exception:
                                pass
                        state["fullmap_combat_yield"] = False
                        state["combat_yield_since"] = None
                        state["atk_mouse_seeded"] = False
                        state["atk_mouse_target"] = None
            except Exception as exc:
                import traceback as _tb
                _log_once_platform(
                    "fullmap_auto_err",
                    "全图巡路异常：%s\n%s" % (exc, _tb.format_exc().rstrip()))
        # P9 全局状态仲裁（BotStateMachine + LootPlanner）
        _p9 = _fullmap_get_p9(state)
        _loot_takeover = False
        if _p9 is not None:
            try:
                _dets_p9 = getattr(snap, "detections", None) if snap else None
                # 与 extract_drops 使用同一屏幕检测坐标系（det.cx / det.cy），避免世界坐标混算与跨层误拾
                _px_p9 = None
                _py_p9 = None
                _rc_pref = str(CONFIG.get("realme_class") or "realme").strip().lower()
                _best_r_conf = -1.0
                for _d in (_dets_p9 or ()):
                    _dn = str(getattr(_d, "name", "") or "").strip().lower()
                    if _dn == _rc_pref or _dn.startswith(_rc_pref + "_"):
                        _cf = float(getattr(_d, "conf", 0.0) or 0.0)
                        if _cf > _best_r_conf:
                            _best_r_conf = _cf
                            _px_p9 = float(getattr(_d, "cx", 0.0))
                            _dcy = getattr(_d, "cy", None)
                            _py_p9 = float(_dcy) if _dcy is not None else None
                if _px_p9 is None:
                    _lb = state.get("realme_last_box")
                    _la = float(state.get("realme_last_at") or 0.0)
                    if _lb is not None and (float(now) - _la) <= 0.5:
                        _px_p9 = 0.5 * (float(_lb[0]) + float(_lb[2]))
                        _py_p9 = 0.5 * (float(_lb[1]) + float(_lb[3]))
                _loot_on = bool(
                    settings.get(
                        "loot_enabled",
                        CONFIG.get("loot_enabled",
                                   CONFIG.get("fullmap_loot_enabled", False)),
                    )
                    if isinstance(settings, dict) else
                    CONFIG.get("loot_enabled",
                               CONFIG.get("fullmap_loot_enabled", False)))
                _drops_p9 = (
                    _p9.extract_drops(
                        _dets_p9,
                        prefixes=CONFIG.get("fullmap_loot_prefixes", ("drop", "item", "meso")),
                        now=now,
                    )
                    if _loot_on else []
                )
                if _drops_p9 and _py_p9 is not None:
                    _max_drop_dy = float(CONFIG.get("fullmap_loot_max_dy_px", 70.0) or 70.0)
                    _drops_p9 = [
                        _dr for _dr in _drops_p9
                        if _dr.get("cy") is None
                        or abs(float(_dr["cy"]) - _py_p9) <= _max_drop_dy
                    ]
                _p9_res = _p9.arbitrate(
                    stuck=(state.get("fullmap_phase") == "RECOVER"),
                    patrol_enabled=bool(CONFIG.get("fullmap_autopilot", False)),
                    fresh_in_box=bool(_combat_takeover and state.get("combat_interrupt_ok")),
                    approach_target=bool(_combat_takeover and not state.get("combat_interrupt_ok")),
                    drops=_drops_p9,
                    player_x=_px_p9,
                    loot_enabled=_loot_on,
                    now=now,
                )
                state["fullmap_bot_state"] = _p9_res["state_name"]
                if (not _combat_takeover and _loot_on
                        and _p9_res["state_name"] == "拾取物品"):
                    _lp = _p9_res["loot_plan"]
                    if _lp["action"] in ("pickup", "walk"):
                        _fsm_loot = state.get("fullmap_fsm")
                        if _fsm_loot is not None and hasattr(_fsm_loot, "cancel_async"):
                            _fsm_loot.cancel_async()
                    if _lp["action"] == "pickup" and _lp["press"] is not None:
                        _lkey = str(
                            (settings.get("loot_key") if isinstance(settings, dict) else None)
                            or CONFIG.get("loot_key")
                            or CONFIG.get("fullmap_loot_key")
                            or "z"
                        ).strip().lower()
                        _kb_tap(_lkey, _human_hold_s(0.05, sigma=0.22, min_s=0.03))
                        _p9.note_loot_attempt(_lp["press"], now=now)
                        _loot_takeover = True
                    elif (_lp["action"] == "walk"
                          and _lp["walk_to"] is not None
                          and _px_p9 is not None):
                        _wdir = "right" if float(_lp["walk_to"]) > _px_p9 else "left"
                        _kb_tap(_wdir, _human_hold_s(0.08, sigma=0.22, min_s=0.04))
                        _loot_takeover = True
            except Exception:
                pass
        if not _combat_takeover and not _loot_takeover:
            try:
                _fullmap_autopilot_step(state, mm, now)
            except Exception as exc:
                import traceback as _tb
                _log_once_platform(
                    "fullmap_auto_err",
                    "全图巡路异常：%s\n%s" % (exc, _tb.format_exc().rstrip()))
        else:
            # 战斗接管期间在攻击间隙随机动鼠标（按住攻击键时函数内部会暂停）
            try:
                _attack_mouse_tick(state, snap, mm, now)
            except Exception as exc:
                _log_once_platform("atk_mouse_err", "[攻击鼠标] 异常：%s" % exc)
        # 阶段停滞探针：放在所有 early-return 之后，任何分支（含战斗接管）停摆都能报，
        # 否则探针会被战斗让行分支整个跳过（实测 15:17:31~15:19:30 完全静默）。
        _loc_now = getattr(mm, "locator", None) or {}
        _ph = state.get("fullmap_phase")
        if state.get("fullmap_stall_phase") != _ph:
            state["fullmap_stall_phase"] = _ph
            state["fullmap_stall_at"] = float(now)
        elif float(now) - float(state.get("fullmap_stall_at") or now) >= 12.0:
            state["fullmap_stall_at"] = float(now)
            _wp_now = _loc_now.get("world_pos")
            log("[全图·停滞] 阶段=%s 已 12s 无进展（世界=%s 平台=%s 边=%s 接管=%s）" % (
                _ph,
                ("(%+.0f,%+.0f)" % (_wp_now[0], _wp_now[1])) if _wp_now else "None",
                _loc_now.get("platform_id"),
                (state.get("fullmap_exec") or {}).get("key") or "-",
                "是" if state.get("fullmap_combat_yield") else "否"))


_PLATFORM_LOGGED: set[str] = set()






class _TimedKeys:
    """定时按键槽位：在主循环的空闲点按单调时钟触发，不另开线程。

    只在调用 poll() 的时刻检查，而 poll() 只会插在「没有方向键动作」的位置，
    所以不会和方向键 / Z 的按下状态交叠。间隔按「距上次实际触发」计算：
    last 只在真正触发时更新，被耽搁时最多补一次，不会累积补发。
    间隔 = 界面基准 interval × 右偏随机系数（中位≈基准，偶尔明显延后），
    另有 3% 概率跳过一拍；每次按下的按住时长按 timed_hold_jitter_pct 右偏随机，
    且不低于 timed_hold_min_s。
    """

    def __init__(self, slots, z_key):
        self._slots = []
        self._z_key = str(z_key).strip().lower()
        self._hold_jitter = max(0.0, min(1.0, float(
            CONFIG.get("timed_hold_jitter_pct", 0.15))))
        self._hold_min = max(0.0, float(CONFIG.get("timed_hold_min_s", 0.06)))
        try:
            _ij = CONFIG.get("timed_interval_jitter_pct", (0.15, 0.25))
            self._interval_jitter = (abs(float(_ij[0])), abs(float(_ij[1])))
        except (TypeError, IndexError, ValueError):
            self._interval_jitter = (0.10, 0.20)
        now = time.monotonic()
        for index, raw in enumerate(slots or (), 1):
            if not isinstance(raw, dict) or not raw.get("enabled"):
                continue                      # 关闭的槽位：不建状态、不打日志
            key = str(raw.get("key", "")).strip().lower()
            if not key:
                log(f"定时槽位 #{index} 已启用但没填按键名，忽略该槽位")
                continue
            if key in ("left", "right"):
                log(f"定时槽位 #{index} 的按键 {key} 与 follow 的方向键冲突，忽略该槽位")
                continue
            try:
                interval = float(raw.get("interval", 0.0))
            except (TypeError, ValueError):
                interval = 0.0
            if interval <= 0:
                log(f"定时槽位 #{index}（{key}）的 interval 无效，忽略该槽位")
                continue
            try:
                hold = float(raw.get("hold", 0.02))
            except (TypeError, ValueError):
                hold = 0.02
            self._slots.append({
                "index": index, "key": key, "interval": interval,
                "hold": max(0.0, hold),
                # 2026-12-20：开启挂机时先按一下——首次 delay=0，首轮 poll 立刻触发；
                # 触发后 _fire 会按 interval×随机系数排下一次（不再是启动后随机首相位）。
                "last": now,
                "delay": 0.0,
                "release_at": 0.0,
                "count": 0, "log_at": now, "z_skip": False, "jc_skip": False,
            })
        if self._slots and CONFIG["normal_enable"]:
            pct = self._hold_jitter
            desc = "，".join(
                f"#{s['index']}:{s['key']} 每{s['interval']:.1f}s "
                f"按住{s['hold'] * 1000:.0f}ms"
                + (f"右偏σ{pct:.2f}" if pct > 0 else "")
                for s in self._slots)
            _diag(f"定时按键槽位已启用：{desc}（按住下限 "
                  f"{self._hold_min * 1000:.0f}ms）")

    def release_due(self, state=None, force=False):
        """抬起到期的定时键；主循环顶部无条件调用，保证任何分支都不会漏抬。

        force=True 用于 jc / 停机：不等按住时长，立刻把定时键全部松开。
        """
        now = time.monotonic()
        for slot in self._slots:
            due = float(slot.get("release_at") or 0.0)
            if not due or (not force and now < due):
                continue
            slot["release_at"] = 0.0
            if state is not None:
                held = state.get("timed_held") or {}
                left = int(held.get(slot["key"], 1)) - 1
                if left > 0:
                    # 同一按键被多个槽位同时按住：等最后一个到期再抬
                    held[slot["key"]] = left
                    continue
                held.pop(slot["key"], None)
            try:
                kb.up(slot["key"])
            except Exception as exc:
                log(f"定时槽位 #{slot['index']}（{slot['key']}）抬键失败"
                    f"（停止时会兜底释放）：{exc}")

    def _next_hold(self, hold):
        """本次按下的按住时长：基准（不低于下限）右偏随机。"""
        base = max(float(hold), self._hold_min)
        pct = max(0.0, self._hold_jitter)
        if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
            value = base if pct <= 0 else base * random.uniform(1.0 - pct, 1.0 + pct)
            return max(self._hold_min, value)
        if pct <= 0:
            pct = 0.20
        return _human_hold_s(base, sigma=pct, min_s=self._hold_min)

    def _next_delay(self, interval):
        """下一次触发间隔：基准 × 右偏随机系数（中位≈基准，偶尔明显延后）。"""
        lo, hi = self._interval_jitter
        sigma = max(0.05, (abs(lo) + abs(hi)) / 2.0)
        if not (CONFIG["human_enabled"] and CONFIG.get("human_lognorm_enabled", True)):
            pct = random.uniform(min(lo, hi), max(lo, hi))
            if random.random() < 0.5:
                pct = -pct
            return max(0.05, float(interval) * (1.0 + pct))
        return _human_hold_s(float(interval), sigma=sigma, min_s=0.05)

    def poll(self, z_held, z_blocked=False, z_key_held=None, direction_keys=None,
             state=None):
        """检查到期槽位并触发，避免与当前按住的攻击键或方向键冲突。

        z_key_held 是当前实际按住的攻击键（群体攻击时可能是群体攻击键）。
        direction_keys 是双层挂机当前按住的方向键集合；冲突槽位延后触发，
        防止定时任务把状态机仍在使用的方向键抬掉。
        """
        if not self._slots:
            return
        # 先处理到期的松键：按住时长不再用 sleep 阻塞主循环，由这里统一抬起
        self.release_due(state)
        keys_in_use = {self._z_key}
        if z_key_held:
            keys_in_use.add(str(z_key_held).strip().lower())
        direction_keys = {
            str(key).strip().lower() for key in (direction_keys or ()) if key
        }
        for slot in self._slots:
            now = time.monotonic()
            if now - slot["last"] < slot["delay"]:
                continue
            if slot["key"] in direction_keys:
                if not slot.get("dir_skip"):
                    slot["dir_skip"] = True
                    _diag(f"定时槽位 #{slot['index']}（{slot['key']}）与按住的 "
                          "双层方向键冲突，松开后补一次")
                continue
            slot["dir_skip"] = False
            if slot["key"] in keys_in_use and z_blocked:
                # jc 在 jc 子区域：Z 槽位暂停（不更新 last，jc 离开后补一次）
                if not slot.get("jc_skip"):
                    slot["jc_skip"] = True
                    _diag(f"定时槽位 #{slot['index']}（{slot['key']}）因 jc 在 jc 子区域暂停")
                continue
            slot["jc_skip"] = False
            if slot["key"] in keys_in_use and z_held:
                # Z 正被 follow 按住：跳过本次，且不更新 last（松开后补一次）
                if not slot["z_skip"]:
                    slot["z_skip"] = True
                    _diag(f"定时槽位 #{slot['index']}（{slot['key']}）与按住中的 "
                        f"{slot['key'].upper()} 冲突，本次跳过，松开后补一次")
                continue
            slot["z_skip"] = False
            if slot.get("release_at"):
                continue                      # 上一次的按住还没抬完，等下一轮
            self._fire(slot, now, state)

    def _fire(self, slot, now, state=None):
        slot["last"] = now                   # 先记时间，避免异常后被反复重试刷屏
        slot["delay"] = self._next_delay(slot["interval"])
        # 3% 概率这次漏按：人类也会漏拍，避免长期严格等间隔
        if random.random() < 0.03:
            _diag(f"定时槽位 #{slot['index']}（{slot['key']}）本次跳过")
            return
        slot["count"] += 1
        hold = self._next_hold(slot["hold"])
        try:
            kb.down(slot["key"])
            # 不 sleep：记录到期时间，由 poll() 下一轮抬起，主循环不再被堵住
            slot["release_at"] = now + max(0.0, hold)
            if state is not None:
                held = state.setdefault("timed_held", {})
                held[slot["key"]] = int(held.get(slot["key"], 0)) + 1
        except Exception as exc:
            slot["release_at"] = 0.0
            try:
                kb.up(slot["key"])
            except Exception:
                pass
            log(f"定时槽位 #{slot['index']}（{slot['key']}）触发失败（忽略）：{exc}")
        # 触发日志按频率汇总：间隔短的多攒几次再打，间隔长的每次都能看到
        if now - slot["log_at"] >= max(5.0, min(slot["interval"], 60.0)):
            slot["log_at"] = now
            _diag(f"定时槽位 #{slot['index']}（{slot['key']}）累计触发 "
                f"{slot['count']} 次（每 {slot['interval']:.1f}s）")


# ====================================================================== #
# 自动吃药：宿主 OCR 识别血条/蓝条 → 低于设定百分比按加血 / 加蓝键
# ====================================================================== #
_VITAL_CACHE = {"key": None, "data": None}


def _vital_state_path() -> str:
    """宿主发布的血条/蓝条 OCR 状态文件路径（优先宿主注入的 vitals_state_path）。"""
    p = globals().get("vitals_state_path")
    if p:
        return str(p)
    if _KEY_CONFIG_PATH:
        return os.path.join(os.path.dirname(_KEY_CONFIG_PATH), "hpmp_state.json")
    return os.path.normpath(os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "hpmp_state.json"))


def _read_vital_state():
    """读取最新血蓝条状态（优先共享内存，回退 JSON 文件）；缺失/损坏/过期返回 None。"""
    path = _vital_state_path()
    shm_hit = False
    try:
        from app import shm_ipc as _shm_ipc
        got = _shm_ipc.read_channel(path, last_seq=_VITAL_CACHE.get("shm_seq"))
        if got is not None:
            seq, got_data = got
            shm_hit = True
            if got_data is not _shm_ipc.UNCHANGED and isinstance(got_data, dict):
                _VITAL_CACHE["shm_seq"] = seq
                _VITAL_CACHE["data"] = got_data
    except Exception:
        shm_hit = False
    if not shm_hit:
        try:
            st = os.stat(path)
            key = (st.st_mtime_ns, st.st_size)
            if key != _VITAL_CACHE["key"]:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                _VITAL_CACHE["key"] = key
                _VITAL_CACHE["data"] = data if isinstance(data, dict) else None
        except (OSError, ValueError):
            _VITAL_CACHE["key"] = None
            _VITAL_CACHE["data"] = None
    data = _VITAL_CACHE["data"]
    if not isinstance(data, dict):
        return None
    try:
        ts = float(data.get("ts") or 0.0)
    except (TypeError, ValueError):
        return None
    if ts <= 0 or time.time() - ts > float(
            CONFIG.get("potion_state_max_age_s", 3.0)):
        return None
    return data


def _release_potion(state, reason=""):
    """松开自动吃药按住的键（测谎/断线/停机兜底）。"""
    hold = state.get("potion_hold") if isinstance(state, dict) else None
    if not hold:
        return
    key = str(hold.get("key") or "")
    state["potion_hold"] = None
    if key:
        try:
            kb.up(key)
        except Exception:
            pass


def _potion_tick(state):
    """主循环每轮调用：先抬起到期药键，再按最新 OCR 百分比判断是否吃药。

    - 血量低于 hp_potion_pct 按加血键；蓝量低于 mp_potion_pct 按加蓝键；
    - 0 = 关闭；条件不满足 / OCR 状态过期 / 没识别到数字 → 不按；
    - 与攻击/方向键同名的药键跳过并提示一次，避免把按住中的键误抬；
    - 同类药两次触发间隔 potion_cooldown_s；按下后由后续 tick 抬键，不阻塞主循环。
    """
    if state.get("jc_suppress"):
        _release_potion(state, "测谎抑制")
        return
    hold = state.get("potion_hold")
    now = time.monotonic()
    if hold:
        if now >= float(hold.get("release_at") or 0.0):
            _release_potion(state, "按住结束")
        return
    hp_th = int(CONFIG.get("hp_potion_pct", 0) or 0)
    mp_th = int(CONFIG.get("mp_potion_pct", 0) or 0)
    if hp_th <= 0 and mp_th <= 0:
        return
    data = _read_vital_state()
    if not data:
        return
    # 勾选框总开关：宿主每轮实时写入 enabled；运行中勾选/取消都下一轮立即生效
    # （状态文件缺该字段时退回启动时读到的 key_config.potion_enabled）
    if not data.get("enabled", bool(CONFIG.get("potion_enabled", False))):
        return
    next_at = state.get("potion_next_at")
    if not isinstance(next_at, dict):
        next_at = state["potion_next_at"] = {}
    blocked = {str(ATTACK_KEY).strip().lower(),
               str(GROUP_ATTACK_KEY).strip().lower(),
               "left", "right", "up", "down"}
    blocked.update(str(k).strip().lower()
                   for k in (state.get("timed_held") or {}).keys())
    picked = None
    for kind, key_name, th, label in (
            ("hp", "hp", hp_th, "血量"),
            ("mp", "mp", mp_th, "蓝量")):
        if th <= 0:
            continue
        bar = data.get(key_name)
        if not isinstance(bar, dict) or not bar.get("ok"):
            continue
        try:
            pct = float(bar.get("pct"))
        except (TypeError, ValueError):
            continue
        if pct >= th:
            continue
        if now < float(next_at.get(kind) or 0.0):
            continue
        cfg_key = "heal_key" if kind == "hp" else "mana_key"
        key = str(CONFIG.get(cfg_key) or "").strip().lower()
        action = "按加血键" if kind == "hp" else "按加蓝键"
        picked = (kind, key, label, pct, th, action)
        break
    if picked is None:
        return
    kind, key, label, pct, th, action = picked
    if not key:
        _log_once(state, "potion_nokey_" + kind,
                  f"[吃药] {label} {pct:.0f}% < {th}% 但未设置药键，跳过")
        return
    if key in blocked:
        _log_once(state, "potion_key_conflict_" + kind + "_" + key,
                  f"[吃药] {('加血键' if kind == 'hp' else '加蓝键')} {key.upper()} "
                  "与攻击/方向键冲突，已跳过；请在界面换一个药键")
        return
    hold_s = random.uniform(0.06, 0.12)
    try:
        kb.down(key)
        state["potion_hold"] = {"key": key, "kind": kind,
                                "release_at": now + hold_s}
        next_at[kind] = now + float(CONFIG.get("potion_cooldown_s", 1.0))
    except Exception as exc:
        state["potion_hold"] = None
        log(f"[吃药] {action} {key.upper()} 失败（忽略）：{exc}")
        return
    log_at = state.get("potion_log_at")
    if not isinstance(log_at, dict):
        log_at = state["potion_log_at"] = {}
    if now - float(log_at.get(kind, 0.0)) >= 2.0:
        log_at[kind] = now
        log(f"[吃药] {label} {pct:.0f}% < {th}% → {action} {key.upper()}")


def _send_alert(state, zone, text):
    """按状态 + 分区域限频发送提醒。失败只记日志，不影响脚本。

    `notify_enabled=False`（默认）时直接返回：不调用 wechat、不产生阻塞，
    丢失判定的时序与松 Z 的时机保持不变。
    """
    if not CONFIG["notify_enabled"]:
        return
    if zone == "ok":
        state["zone"] = zone
        return
    now = time.monotonic()
    stamps = state.setdefault("alert_at", {})
    gap = now - stamps.get(zone, -1e9)
    limit = CONFIG["alert_repeat"] if zone == state.get("zone") else CONFIG["alert_cooldown"]
    state["zone"] = zone
    if gap < limit:
        return
    try:
        wechat.send(text, to=NOTIFY_TO)
        _diag(f"已发送微信提醒（{zone}，收件人={NOTIFY_TO}）")
    except Exception as exc:
        log(f"微信提醒发送失败（忽略，不影响脚本）：{exc}")
    stamps[zone] = now




def _log_once(state, key, text):
    """同一类提示只在状态变化时打印一次，避免刷屏。"""
    if state.get(key) == text:
        return
    state[key] = text
    log(text)









# ====================================================================== #
# 双层挂机模式（dual_layer）：绳子 + 安全区 + 跳跃切换层
# ====================================================================== #

def _rope_nearest_point(rope, px, py):
    """求绳子上距离 (px, py) 最近的点和距离。

    rope: {"p1": [x,y], "p2": [x,y]}，小地图局部坐标
    返回 ((nx, ny), dist) 或 (None, None)。
    """
    try:
        p1 = [float(v) for v in rope["p1"]]
        p2 = [float(v) for v in rope["p2"]]
    except (KeyError, TypeError, ValueError):
        return None, None
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    L2 = dx * dx + dy * dy
    if L2 < 1e-6:
        return (p1[0], p1[1]), math.hypot(px - p1[0], py - p1[1])
    t = ((px - p1[0]) * dx + (py - p1[1]) * dy) / L2
    t = max(0.0, min(1.0, t))
    nx = p1[0] + t * dx
    ny = p1[1] + t * dy
    dist = math.hypot(px - nx, py - ny)
    return (nx, ny), dist


def _dl_rope_list(settings):
    """读出绳子列表：新格式 rope_lines 优先，旧版单根 rope_line 兼容。"""
    raw = None
    if isinstance(settings, dict):
        raw = settings.get("rope_lines")
    if not raw:
        raw = CONFIG.get("dual_layer_rope_lines")
    out = []
    if isinstance(raw, list):
        for r in raw:
            if not isinstance(r, dict) or not r.get("p1") or not r.get("p2"):
                continue
            try:
                out.append({
                    "p1": [float(r["p1"][0]), float(r["p1"][1])],
                    "p2": [float(r["p2"][0]), float(r["p2"][1])],
                })
            except (TypeError, ValueError, IndexError):
                continue
    if not out:
        legacy = None
        if isinstance(settings, dict):
            legacy = settings.get("rope_line")
        legacy = legacy or CONFIG.get("dual_layer_rope_line")
        if isinstance(legacy, dict) and legacy.get("p1") and legacy.get("p2"):
            try:
                out.append({
                    "p1": [float(legacy["p1"][0]), float(legacy["p1"][1])],
                    "p2": [float(legacy["p2"][0]), float(legacy["p2"][1])],
                })
            except (TypeError, ValueError, IndexError):
                pass
    return out


def _dl_rope_metrics(rope):
    """绳子几何：x=水平中心，top=上端 Y，bot=下端 Y；无效返回 None。"""
    try:
        p1, p2 = rope["p1"], rope["p2"]
        x1, y1 = float(p1[0]), float(p1[1])
        x2, y2 = float(p2[0]), float(p2[1])
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    if math.hypot(x2 - x1, y2 - y1) <= 2.0:
        return None
    return {"x": (x1 + x2) / 2.0,
            "top": min(y1, y2), "bot": max(y1, y2)}


def _dl_tp_list(settings):
    """读出瞬移点列表（小地图局部坐标）。"""
    raw = None
    if isinstance(settings, dict):
        raw = settings.get("teleport_points")
    if raw is None:
        raw = CONFIG.get("dual_layer_teleport_points")
    out = []
    for p in raw or []:
        try:
            if isinstance(p, dict):
                out.append({"x": float(p.get("x") or 0),
                            "y": float(p.get("y") or 0)})
            else:
                out.append({"x": float(p[0]), "y": float(p[1])})
        except (TypeError, ValueError, IndexError):
            continue
    return out


def _dl_drop_list(settings):
    """读出下跳点列表（小地图局部坐标，上层→下层用）。"""
    raw = None
    if isinstance(settings, dict):
        raw = settings.get("drop_points")
    if raw is None:
        raw = CONFIG.get("dual_layer_drop_points")
    out = []
    for p in raw or []:
        try:
            if isinstance(p, dict):
                out.append({"x": float(p.get("x") or 0),
                            "y": float(p.get("y") or 0)})
            else:
                out.append({"x": float(p[0]), "y": float(p[1])})
        except (TypeError, ValueError, IndexError):
            continue
    return out


def _dl_layer(me_cy, safe_zones, ropes):
    """按安全区 Y 判定当前层：离哪个安全区的 Y 区间最近就算哪层。

    安全区按 Y 中点从上到下排序，上半数=upper、下半数=lower；
    只有 1 个安全区时用它自己的 Y 中点分上下；没有安全区时退回绳子几何。
    """
    zones = []
    for z in safe_zones or []:
        if not isinstance(z, dict):
            continue
        try:
            y = float(z.get("y") or 0)
            h = float(z.get("h") or 0)
        except (TypeError, ValueError):
            continue
        if h <= 0:
            continue
        zones.append((y, y + h, y + h / 2.0))
    if len(zones) >= 2:
        zones.sort(key=lambda t: t[2])

        def _dist(z):
            y0, y1, _mid = z
            if y0 <= me_cy <= y1:
                return 0.0
            return min(abs(me_cy - y0), abs(me_cy - y1))

        idx = min(range(len(zones)), key=lambda i: _dist(zones[i]))
        return "upper" if idx < len(zones) / 2.0 else "lower"
    if len(zones) == 1:
        _y0, _y1, mid = zones[0]
        return "upper" if me_cy < mid else "lower"
    tops, bots = [], []
    for r in ropes or []:
        m = _dl_rope_metrics(r)
        if m is None:
            continue
        tops.append(m["top"])
        bots.append(m["bot"])
    if tops:
        tops.sort()
        bots.sort()
        if me_cy <= tops[len(tops) // 2] + 1.0:
            return "upper"
        if me_cy >= bots[len(bots) // 2] - 1.0:
            return "lower"
    return None


def _dl_update_layer(state, raw, mm):
    """判层迟滞：连续 N 个新小地图帧一致 + 持续 window_s 才切换，避免边界抖动来回跳。

    以前只要求连续 2 帧（约 0.15s），层判定在 upper/lower 间 1-2s 内反复抖动，
    导致切层方向错乱。现在额外要求 pending_raw 持续稳定 ≥0.5s 才允许切换，
    抖动时保持旧的稳定层，不跟着噪声来回跳。
    """
    if raw is None:
        return state.get("dl_layer_stable")
    need = max(1, int(CONFIG.get("dual_layer_layer_confirm_frames", 3)))
    if not CONFIG.get("human_enabled", False):
        need = 1
    window_s = max(0.0, float(CONFIG.get("dual_layer_layer_stable_window_s", 0.5)))
    seq = getattr(mm, "seq", None)
    stamp = seq if seq is not None else getattr(mm, "ts", None)
    now = time.monotonic()
    stable = state.get("dl_layer_stable")
    if stable is None:
        state["dl_layer_stable"] = raw
        state["dl_layer_pending_raw"] = raw
        state["dl_layer_confirm"] = need
        state["dl_layer_pending_since"] = now
        state["dl_layer_last_seq"] = stamp
        return raw
    if stamp is not None and stamp == state.get("dl_layer_last_seq"):
        return stable
    state["dl_layer_last_seq"] = stamp
    if raw == state.get("dl_layer_pending_raw"):
        state["dl_layer_confirm"] = int(state.get("dl_layer_confirm") or 0) + 1
    else:
        state["dl_layer_pending_raw"] = raw
        state["dl_layer_confirm"] = 1
        state["dl_layer_pending_since"] = now
    pending_since = float(state.get("dl_layer_pending_since") or now)
    if (int(state.get("dl_layer_confirm") or 0) >= need
            and (window_s <= 0.0 or now - pending_since >= window_s)
            and raw != stable):
        state["dl_layer_stable"] = raw
        log(f"[双层挂机] 判层切换为 {raw}（连续 {need} 帧 + 稳定 {window_s:.1f}s）")
        return raw
    return state.get("dl_layer_stable")


def _dl_idle_wait_eff(base_s):
    """无怪切层阈值：拟人化开启时按右偏对数正态浮动，避免每次都卡在 5.000s。"""
    if not CONFIG.get("human_enabled", False):
        return float(base_s)
    return float(base_s) * _rand_s(
        CONFIG.get("dual_layer_idle_jitter", (0.8, 1.2)), 1.0)


def _dl_interrupt_for_fight(state, snap, mm, now,
                            max_above_px=None, max_below_px=None):
    """切层途中若攻击范围内出现可打的怪：取消切层，回 IDLE 先打。

    max_above_px / max_below_px 用来忽略明显在另一层的目标（屏幕像素）：
    下层阶段忽略“比 realme 高很多”的怪，上层下跳时忽略“比 realme 低很多”的怪。
    """
    if snap is None or mm is None:
        return False
    try:
        res = _attack_probe(snap, state, mm, False)
    except Exception:
        return False
    # 只信“真值/短暂续接”的 realme 位置。兜底（记忆过期后的平台中心/锚点）
    # 很可能落在另一层，拿它判定会反复打断下跳/走位。
    if state.get("probe_source") != "真值":
        return False
    has = bool(res[0])
    if has and (max_above_px is not None or max_below_px is not None):
        mbox, rbox = res[2], res[3]
        if mbox is not None and rbox is not None:
            m_cy = (float(mbox[1]) + float(mbox[3])) / 2.0
            r_cy = (float(rbox[1]) + float(rbox[3])) / 2.0
            dy = m_cy - r_cy
            if max_above_px is not None and dy < -float(max_above_px):
                has = False      # 怪在更上层，不属于当前层
            if max_below_px is not None and dy > float(max_below_px):
                has = False      # 怪在更下层，不打断下跳
    if not has:
        return False
    if state.get("dl_on_rope"):
        # 已经挂在绳子上：不要为打怪取消爬绳，否则下次重新抓绳的跳跃会把人跳下来
        return False
    _dl_release_dirs(state)
    state["dl_phase"] = "IDLE"
    state["dl_tp_target"] = None
    state["dl_drop_target"] = None
    state["dl_active_rope"] = None
    state["dl_drop_no_rope"] = False
    state["dl_drop_shift_until"] = None
    state["dl_drop_shift_dir"] = None
    state["dl_no_monster_since"] = None
    state["dl_idle_wait_eff"] = None
    state["dl_hesitate_until"] = None
    state["dl_tp_settle_until"] = None
    state["dl_tp_nudge_until"] = None
    state["dl_phase_enter_at"] = now
    _z_release(state, "双层挂机：切层途中发现可打目标")
    log("[双层挂机] 切层途中出现可打目标，取消切层先打怪")
    return True


def _dl_far_same_layer_target(snap, state, meta):
    """寻怪矩形里没目标时，找一只同层、更远的怪，避免停在瞬移点/绳子前。

    同层判定用屏幕纵向差（默认 ≤90px）；只认 realme 真值，兜底位置不追。
    返回 ((dx, dy, dist), meta) 或 None。
    """
    if snap is None or not meta.get("truth"):
        return None
    rm = meta.get("realme")
    if not rm:
        return None
    rx, ry = float(rm[0]), float(rm[1])
    # 同层判定要和攻击纵向范围一致，否则 dy 46~90px 的怪会被“追”却永远打不到，
    # 追击期间还会清零无怪计时 → 原地冻结、永不换层。
    _ady = float(CONFIG.get("attack_dy_max_px", 45))
    dy_max = float(CONFIG.get("dual_layer_same_layer_dy_px", _ady + 10.0))
    best = None
    cands = []
    for mon in _outer_class_dets(snap, MONSTER):
        try:
            mb = tuple(float(v) for v in mon.screen_xyxy)
            mx, my = (float(v) for v in mon.screen_center)
        except (TypeError, ValueError):
            continue
        if abs(my - ry) > dy_max:
            continue                      # 纵向差太大，视为另一层
        if _attack_blacklist_hit(state, mb):
            continue
        if _patrol_skip_hit(state, mb):
            continue
        d = math.hypot(mx - rx, my - ry)
        cand = {"box": mb, "center": (mx, my), "dist": d,
                "track_id": getattr(mon, "track_id", None)}
        cands.append(cand)
        if best is None or d < best["dist"]:
            best = cand
    if best is None:
        return None
    cands.sort(key=lambda c: c["dist"])
    d, mb, (mx, my) = best["dist"], best["box"], best["center"]
    return ((rx - mx, ry - my, d),
            {"box": mb, "target": (mx, my), "realme": (rx, ry),
             "truth": True, "candidates": len(cands), "candidate_list": cands,
             "source": meta.get("source")})


def _dl_tp_margin_ok(safe_zones, me_cx, me_cy, dx):
    """追怪瞬移方向的安全区余量是否足够；不够就只走位，防止跳下平台。"""
    if not safe_zones:
        return True
    lo, hi = _safe_zone_x_range(safe_zones, me_cy)
    if lo is None or hi is None:
        return True
    need = float(CONFIG.get("dual_layer_tp_edge_margin_px", 30.0))
    if abs(dx) < 2.0:
        return False
    if dx > 0:      # 怪物在左 → 瞬移方向 left
        return (me_cx - lo) >= need
    return (hi - me_cx) >= need


def _dl_pick_transition(state, me_cx, me_cy, tps, ropes, now, up_bound=None):
    """下层无怪：在瞬移点和绳子入口里选最近的一个。

    距离接近（默认 ≤3px）时瞬移点优先；被拉黑的瞬移点跳过。
    up_bound 为当前层上边界（多层挂机时传入）：向上切层只接受真正能往上爬
    的绳子——绳子必须跨越当前层上边界（绳顶越过上边界、绳底在上边界之下），
    否则整根绳都在本层内或挂在上一层，爬不出去（会表现为原地跳）。
    "人在绳顶之上"只在水平已贴到绳（|dx|≤8px）时才判断：小地图是斜视角，
    人物走到别的 X 后 Y 会变，跨 X 比较 Y 会误杀合法绳。
    返回 (dist, kind, item, priority) 或 None。
    """
    blocked = state.get("dl_tp_blocked") or {}
    # 顺手清掉已过期的拉黑项，避免长期运行一直累积
    for _k in [k for k, until in blocked.items()
               if float(until or 0.0) <= now]:
        blocked.pop(_k, None)
    rope_blocked = state.get("dl_rope_blocked") or {}
    for _k in [k for k, until in rope_blocked.items()
               if float(until or 0.0) <= now]:
        rope_blocked.pop(_k, None)
    tp_best = None
    for tp in tps:
        key = (round(tp["x"], 1), round(tp["y"], 1))
        if now < float(blocked.get(key) or 0.0):
            continue
        d = math.hypot(tp["x"] - me_cx, tp["y"] - me_cy)
        if tp_best is None or d < tp_best[0]:
            tp_best = (d, "tp", tp, 0)
    rope_best = None
    for rope in ropes:
        m = _dl_rope_metrics(rope)
        if m is None:
            continue
        rkey = (round(m["x"], 1), round(m["top"], 1), round(m["bot"], 1))
        if now < float(rope_blocked.get(rkey) or 0.0):
            continue
        # 向上切层只接受"能从下往上抓"的绳：
        #   · 水平已贴绳时，人不能站在绳顶之上（抓不到）；
        #   · 多层模式要求绳子真正跨越当前层上边界：绳顶越过上边界、绳底在上
        #     边界之下。绳顶没越过 → 整根绳在本层内；绳底也在上边界之上 →
        #     绳挂在上一层，本层够不到。两种情况都排除，避免原地跳。
        if (abs(float(m["x"]) - me_cx) <= 8.0
                and me_cy < float(m["top"]) - 1.0):
            continue
        if up_bound is not None and not math.isinf(float(up_bound)):
            if float(m["top"]) >= float(up_bound) - 1.0:
                continue
            if float(m["bot"]) < float(up_bound) - 1.0:
                continue
        d = math.hypot(m["x"] - me_cx, m["bot"] - me_cy)
        if rope_best is None or d < rope_best[0]:
            rope_best = (d, "rope", rope, 1)
    if tp_best is None:
        return rope_best
    if rope_best is None:
        return tp_best
    prefer_px = max(0.0, float(CONFIG.get("dual_layer_tp_prefer_px", 3.0)))
    return tp_best if tp_best[0] <= rope_best[0] + prefer_px else rope_best


def _sleep_cancellable(state, seconds):
    """小步睡眠：测谎抑制开始就提前返回 False，避免长按键里读不到状态。"""
    end = time.monotonic() + max(0.0, float(seconds))
    while True:
        if state.get("jc_suppress"):
            return False
        left = end - time.monotonic()
        if left <= 0:
            return True
        sleep(min(left, 0.02))


def _dl_move_stuck(state, phase, me_cx, now, window_s=1.2, min_px=0.8):
    """水平走位卡住检测（按阶段自动重置）。

    APPROACH / MOVE_TO_TP 原来只有 25s 总超时，撞墙或被地形挡住时会一直按着
    方向键直到超时。这里在同一阶段内观察 X 位移：连续 window_s 秒移动不足
    min_px 就判定被挡，交给调用方换入口。
    """
    token = (phase, state.get("dl_phase_enter_at"))
    if state.get("dl_move_token") != token:
        state["dl_move_token"] = token
        state["dl_move_first_x"] = me_cx
        state["dl_move_first_at"] = now
        return False
    t0 = float(state.get("dl_move_first_at") or now)
    if now - t0 < window_s:
        return False
    moved = abs(me_cx - float(state.get("dl_move_first_x") or me_cx))
    state["dl_move_first_x"] = me_cx
    state["dl_move_first_at"] = now
    return moved < min_px


def _dl_teleport_up(state):
    """在瞬移点按「上 + 瞬移键」切到上层；返回按键注入是否成功。"""
    tele = str(CONFIG.get("teleport_key") or "g").strip().lower()
    gap = _rand_ms(CONFIG.get("patrol_teleport_gap_ms", (24, 56)))
    g_pair = CONFIG.get("patrol_teleport_key_hold_ms") or (40.0, 70.0)
    try:
        g_lo, g_hi = float(g_pair[0]), float(g_pair[1])
    except (TypeError, ValueError, IndexError):
        g_lo, g_hi = 40.0, 70.0
    if g_hi < g_lo:
        g_lo, g_hi = g_hi, g_lo
    g_hold_ms = _rand_ms((max(1.0, g_lo), max(1.0, g_hi))) * 1000.0
    d_hold = _rand_ms(CONFIG.get("patrol_teleport_dir_hold_ms",
                                (70, 110)))
    settle = _rand_ms(CONFIG.get("patrol_teleport_settle_ms",
                                (30, 60)))
    if CONFIG["human_enabled"]:
        pre = _rand_ms((50, 150))
        _diag(f"[拟人化] 换层瞬移起手 {pre*1000:.0f}ms")
        if not _sleep_cancellable(state, pre):
            return False
    _release_inputs(state, "瞬移点换层前松开已有按键")
    ok = True
    try:
        kb.down("up")
        state["dir_held"] = "up"
        if not _sleep_cancellable(state, gap):
            return False
        kb.down(tele)
        state["tp_g_held"] = True
        if not _sleep_cancellable(state, g_hold_ms / 1000.0):
            return False
        kb.up(tele)
        state["tp_g_held"] = False
        if not _sleep_cancellable(state, d_hold):
            return False
        kb.up("up")
        state["dir_held"] = None
    except Exception as exc:
        ok = False
        log(f"[双层挂机] 瞬移点按键失败：{exc}")
    finally:
        _release_teleport_key(state, "瞬移点换层收尾")
        _release_dir(state, "瞬移点换层收尾")
        _sleep_cancellable(state, settle)
    return ok


def _rope_valid(rope):
    """检查绳子数据是否有效（两个端点齐全且不重合）。"""
    if not rope:
        return False
    try:
        p1 = [float(v) for v in rope.get("p1", [])]
        p2 = [float(v) for v in rope.get("p2", [])]
    except (TypeError, ValueError):
        return False
    if len(p1) < 2 or len(p2) < 2:
        return False
    return math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 2.0


def _safe_zone_x_range(safe_zones, me_cy, y_tol=4.0):
    """按当前层取安全区的 X 范围，返回 (min_left, max_right)。

    只取“一块”安全区，绝不把多块取并集：
    - 多块 Y 区间因容差重叠时，取 Y 中点离 me_cy 最近的那块；
    - 跳跃/换层瞬间一块都不覆盖时，同样取最近的那块。
    并集会把另一层更宽的边界算进来（上层 117 / 下层 158 取并集 → 158），
    角色在上层也能走到 158，直接走出平台。
    """
    if not safe_zones:
        return (None, None)
    zones = []
    for z in safe_zones:
        try:
            zx, zy, zw, zh = (float(z.get("x", 0)), float(z.get("y", 0)),
                              float(z.get("w", 0)), float(z.get("h", 0)))
        except (AttributeError, TypeError, ValueError):
            continue
        if zw <= 0:
            continue
        zones.append((zx, zx + zw, zy, zh))
    if not zones:
        return (None, None)
    covered = [v for v in zones
               if v[3] <= 0 or (v[2] - y_tol <= me_cy <= v[2] + v[3] + y_tol)]
    pool = covered or zones
    zx0, zx1, zy, zh = min(
        pool, key=lambda v: abs(me_cy - (v[2] + v[3] / 2.0)))
    return (zx0, zx1)


def _safe_zone_contains(safe_zones, px, py, padding_px=15.0):
    """检查点 (px, py) 是否在任一安全区内。

    仅检查 X 坐标（水平范围），Y 方向不限制——因为 Y 是绳子上/下切换层的方向，
    跳跃时 Y 必然大幅变化，安全区只管水平范围不跑出。

    padding_px: 安全区边界外的宽容像素（默认 15px），覆盖绳子在安全区边界空档、
                跳跃时 X 轻微漂移等常见情况。
    """
    if not safe_zones:
        return True       # 没设安全区视为不限制
    for z in safe_zones:
        try:
            x, y, w, h = (float(z.get("x", 0)), float(z.get("y", 0)),
                          float(z.get("w", 0)), float(z.get("h", 0)))
        except (AttributeError, TypeError, ValueError):
            continue
        if w <= 0:
            continue
        # 只检查 X 在范围内，Y 完全跳过；加 padding 覆盖边界空档和跳跃漂移
        if x - padding_px <= px <= x + w + padding_px:
            return True
    return False


def _safe_zone_nearest_edge(safe_zones, px, padding_px=15.0):
    """找到离 px 最近的安全区 X 边界。

    返回 (target_x, direction, dist)：
      - target_x: 目标边界的 X 坐标
      - direction: 应该往哪个方向走才能回到安全区 ("left" 或 "right")
      - dist: 距离边界还有多远
    如果 px 已经在某个安全区内（含 padding 宽容）→ 返回 (None, None, 0.0)
    """
    if not safe_zones:
        return (None, None, 0.0)
    best = None   # (target_x, direction, dist)
    for z in safe_zones:
        try:
            x = float(z.get("x", 0))
            w = float(z.get("w", 0))
        except (AttributeError, TypeError, ValueError):
            continue
        if w <= 0:
            continue
        right = x + w
        if px < x - padding_px:
            # 在安全区左边界的 padding 之外 → 往右走到 x（正好到边界）
            d = (x - padding_px) - px
            cand = (x - padding_px, "right", d)
        elif px > right + padding_px:
            # 在安全区右边界的 padding 之外 → 往左走到 right
            d = px - (right + padding_px)
            cand = (right + padding_px, "left", d)
        else:
            # 已经在安全区或 padding 宽容范围内 → 不算越界
            return (None, None, 0.0)
        if best is None or cand[2] < best[2]:
            best = cand
    return best or (None, None, 0.0)


def _dl_get_realme_local(mm, snap):
    """获取 realme 的小地图局部坐标。返回 (lx, ly) 或 None。"""
    zone = getattr(mm, "zone", None)
    if zone is None:
        return None
    ox, oy = float(zone[0]), float(zone[1])
    thr = float(CONFIG.get("realme_attack_min_conf", 0.30))
    realmes = _outer_class_dets(snap, REALME, thr)
    if not realmes:
        return None
    best = max(realmes, key=lambda d: float(getattr(d, "conf", 0.0)))
    try:
        rx, ry = (float(v) for v in best.screen_center)
    except (TypeError, ValueError, IndexError):
        return None
    return (rx - ox, ry - oy)


def _dl_dir_down(state, key):
    """按下一个方向键，管理 state['dl_dirs'] set。

    水平换向（left↔right）与平台/巡逻共用 _human_turn_transition：相反方向还按着时，
    先让旧方向继续走一小段 human_turn_follow_ms，收脚后按 human_turn_windup_ms
    的枢轴间隔再按新方向，可选过冲反按；该层首次起步补一次很短的确认延迟。
    上/下键是爬绳状态切换，不做转身过渡。
    """
    state.setdefault("dl_dirs", set())
    if key not in ("left", "right"):
        try:
            if key not in state["dl_dirs"]:
                kb.down(key)
                state["dl_dirs"].add(key)
        except Exception:
            pass
        return
    opposite = "right" if key == "left" else "left"
    try:
        if key in state["dl_dirs"]:
            # 已经按住目标方向：把可能残留的反方向松开即可
            if opposite in state["dl_dirs"]:
                _dl_dir_up(state, opposite)
            return
        reverse_held = opposite in state["dl_dirs"]
        # old_key 明确给 ""（没有旧键），避免把平台挂机按住的键误当成旧方向；
        # 枢轴优先用 human_turn_windup_ms，缺字段才回退双层自己的间隔。
        turned = _human_turn_transition(
            state, key,
            old_key=opposite if reverse_held else "",
            release=lambda: _dl_dir_up(state, opposite),
            pivot_pair=(CONFIG.get("human_turn_windup_ms")
                        or CONFIG.get("dual_layer_direction_change_gap_ms")))
        if not turned and CONFIG.get("human_enabled", False):
            # 该层首次起步：一次很短的确认延迟，和平台走位保持一致
            sleep(_rand_ms(CONFIG.get("platform_press_reaction_ms", (0, 0))))
        kb.down(key)
        state["dl_dirs"].add(key)
        # 按下方向键后角色转向该侧：同步朝向，回到 IDLE 打怪时可直接复用。
        state["realme_facing"] = key
        state["realme_facing_at"] = time.monotonic()
        state["facing_cmd_at"] = time.monotonic()
    except Exception:
        pass


def _dl_dir_up(state, key):
    """松开一个方向键。"""
    state.setdefault("dl_dirs", set())
    if key in state["dl_dirs"]:
        try:
            kb.up(key)
        except Exception:
            pass
        state["dl_dirs"].discard(key)


def _dl_release_dirs(state):
    """松开所有双层挂机按住的方向键。"""
    for key in list(state.get("dl_dirs", set())):
        _dl_dir_up(state, key)
    state["dl_dirs"] = set()


def _dl_jump(state, grab=False):
    """执行一次跳跃（jump_key 按下 → 松开）。

    grab=True 表示"起跳抓绳"：抓绳本来就要在贴绳位置跳，
    此时只禁止已真正锁绳（dl_climb_latched）的情况，
    不能因为几何贴绳（dl_on_rope 的 climbing 分支）把这一跳吞掉，
    否则甜区起跳只会按方向键、原地左右走，看起来像"跳反"。
    """
    if grab:
        if state.get("dl_climb_latched"):
            return
    elif state.get("dl_on_rope"):
        # 已经挂在绳子上：再按跳就是主动下绳，直接忽略。
        # 但下跳阶段（DROP_DOWN）的跳键被吞会导致“下跳 4 次仍未下去”，
        # 这里打一行诊断，确认是不是残留的锁绳状态把跳键吃了。
        if state.get("dl_phase") == "DROP_DOWN":
            log(f"[双层挂机][诊断] 下跳跳键被 dl_on_rope 吞掉"
                f"（latched={1 if state.get('dl_climb_latched') else 0}，"
                f"phase={state.get('dl_phase')}）")
        return
    # 在绳上的保护由上面的 dl_on_rope 负责（已锁绳 / 几何贴绳即可）；
    # 不再用"外层姿态=中间"无条件禁跳——贴绳抓绳时模型常报中间，
    # 会把抓绳必需的那一跳吞掉，表现为站在绳下不跳。
    key = str(CONFIG.get("jump_key", "c"))
    try:
        kb.down(key)
        # _rand_ms 已返回秒，不能再除 1000（否则跳键按住时长≈0）
        sleep(_rand_ms(CONFIG["platform_jump_hold_ms"]))
        kb.up(key)
    except Exception:
        pass


# 双层挂机按键名映射
_DL_HOLD_KEYS = ("up", "down", "left", "right")


def _dl_rope_region(me_cx, me_cy, me_h, rope_x, top_y, bot_y, x_tol):
    """判断角色相对绳子在哪：above=上层平台 / below=下层平台 / climbing=在绳子上。

    用黄菱形**中心点**判定（不是边缘），避免站在平台边缘时被误判成在绳子上：
      - 中心在绳子上端以上 → above
      - 中心在绳子下端以下 → below
      - 中心在绳子 Y 范围内 + X 对齐绳子 → climbing（挂在绳子上 X 会被吸附到绳子 X）
      - 中心在绳子 Y 范围内但 X 没对齐 → 站在平台边缘，按 Y 归到上层/下层
    """
    mid_y = (top_y + bot_y) / 2.0
    if me_cy < top_y:
        return "above"
    if me_cy > bot_y:
        return "below"
    if abs(me_cx - rope_x) <= x_tol:
        return "climbing"
    return "above" if me_cy < mid_y else "below"


def _drop_nowhere_shift(state, ropes, safe_zones, me_cx, me_cy, layer, now) -> bool:
    """未配置下跳点时：若人正站在绳子上，先横移离绳，本次不下跳。

    在绳上「原地 下+跳」只会滑到绳中段（小于绳底），随后被判“仍在绳上”
    再爬上顶层，形成上下死循环（实机约 4s 一轮）。这里改成先朝同层安全区
    中心一侧退开绳子再跳；横移多次仍离不开（被墙/边界挡住）才回退旧的
    原地跳，避免引入新的死锁。

    返回 True 表示已接管本次动作（调用方应直接 return）。
    """
    if not bool(CONFIG.get("dual_layer_drop_nowhere_off_rope", True)):
        return False
    x_tol = float(CONFIG.get("dual_layer_drop_nowhere_rope_x_tol_px", 8.0))
    y_pad = float(CONFIG.get("dual_layer_drop_nowhere_rope_y_pad_px", 3.0))
    near_rope = None
    near_dx = None
    for rope in ropes or []:
        m = _dl_rope_metrics(rope)
        if m is None:
            continue
        dx = abs(float(m["x"]) - me_cx)
        if dx > x_tol:
            continue
        if not (float(m["top"]) - y_pad <= me_cy <= float(m["bot"]) + y_pad):
            continue
        if near_dx is None or dx < near_dx:
            near_dx, near_rope = dx, m
    if near_rope is None:
        return False
    n = int(state.get("dl_drop_nowhere_n") or 0)
    n_max = max(1, int(CONFIG.get("dual_layer_drop_nowhere_shift_max", 2)))
    if n >= n_max:
        return False          # 多次横移仍离不开绳子 → 回退旧的原地跳
    # 朝同层安全区中心一侧退（贴着绳子往平台里走）；取不到就随机
    shift_dir = None
    if safe_zones:
        try:
            zone = min(safe_zones,
                       key=lambda z: abs(float(z.get("x", 0.0))
                                          + float(z.get("w", 0.0)) / 2.0 - me_cx))
            zone_cx = (float(zone.get("x", 0.0))
                       + float(zone.get("w", 0.0)) / 2.0)
            shift_dir = "left" if zone_cx <= me_cx else "right"
        except (AttributeError, TypeError, ValueError):
            shift_dir = None
    if shift_dir not in ("left", "right"):
        shift_dir = random.choice(("left", "right"))
    shift_s = (_rand_s(CONFIG.get("dual_layer_drop_shift_s", (0.6, 1.0)))
               if CONFIG.get("human_enabled", False) else 0.8)
    state["dl_drop_nowhere_n"] = n + 1
    state["dl_drop_from_layer"] = layer
    state["dl_prepare_first_y"] = me_cy
    state["dl_prepare_jumps"] = 0
    state["dl_prepare_down_at"] = None
    state["dl_active_rope"] = None
    state["dl_drop_no_rope"] = True
    state["dl_drop_shift_dir"] = shift_dir
    state["dl_drop_shift_until"] = now + shift_s
    state["dl_switch_from_y"] = me_cy
    state["dl_drop_used"] = None
    state["dl_drop_chain"] = 0
    # 借用 DROP_DOWN 的横移分支执行这次离绳（不需要新增状态机）
    state["dl_phase"] = "DROP_DOWN"
    log(f"[双层挂机] 未配置下跳点且脚下有绳子 X={float(near_rope['x']):.1f}，"
        f"先向{shift_dir}横移 {shift_s:.1f}s 离开绳子再下跳"
        f"（第 {n + 1}/{n_max} 次）")
    return True


def _ml_levels(settings, drops, ropes=None, tps=None) -> list:
    """多层挂机层级表：显式 levels 优先，否则按连接器 Y 聚类自动推导。

    锚点 = 下跳点 Y + 绳子两端 Y + 瞬移点 Y（都是“层”的标志物），
    少于 2 层返回 []。
    """
    raw = settings.get("levels") if isinstance(settings, dict) else None
    if isinstance(raw, list) and raw:
        out = []
        for i, lv in enumerate(raw):
            try:
                out.append({"id": i,
                            "y_min": float(lv["y_min"]),
                            "y_max": float(lv["y_max"])})
            except (TypeError, ValueError, KeyError):
                continue
        if len(out) >= 2:
            out.sort(key=lambda v: v["y_min"])
            for i, lv in enumerate(out):
                lv["id"] = i
            return out
    ys = []
    for dp in drops or []:
        try:
            ys.append(float(dp["y"]))
        except (TypeError, ValueError, KeyError):
            continue
    for r in ropes or []:
        for key in ("p1", "p2"):
            p = r.get(key) if isinstance(r, dict) else None
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                try:
                    ys.append(float(p[1]))
                except (TypeError, ValueError):
                    pass
    for tp in tps or []:
        try:
            ys.append(float(tp["y"]))
        except (TypeError, ValueError, KeyError):
            continue
    # 安全区也算层锚点：每块安全区都画在某一层平台上，
    # 用它的 Y 中点可以补上“该层没有下跳点/绳端/瞬移点”的空缺。
    _zones = settings.get("safe_zones") if isinstance(settings, dict) else None
    if not _zones:
        _zones = CONFIG.get("dual_layer_safe_zones") or []
    for z in _zones or []:
        try:
            ys.append(float(z.get("y", 0)) + float(z.get("h", 0)) / 2.0)
        except (AttributeError, TypeError, ValueError):
            continue
    if len(ys) < 2:
        return []
    ys.sort()
    cluster = float(CONFIG.get("multi_layer_level_cluster_px", 8.0))
    centers = []
    for y in ys:
        if centers and y - centers[-1] <= cluster:
            centers[-1] = (centers[-1] + y) / 2.0
        else:
            centers.append(y)
    if len(centers) < 2:
        return []
    edges = [(a + b) / 2.0 for a, b in zip(centers, centers[1:])]
    out = []
    for i in range(len(centers)):
        out.append({
            "id": i,
            "y_min": float("-inf") if i == 0 else edges[i - 1],
            "y_max": float("inf") if i == len(centers) - 1 else edges[i],
        })
    return out


def _ml_level_of(me_cy, levels):
    for lv in levels or []:
        if float(lv["y_min"]) <= me_cy < float(lv["y_max"]):
            return int(lv["id"])
    return None


def _ml_route_dir(state, level, levels) -> str:
    """多层挂机路由：到顶转下、到底转上，中间层保持当前巡层方向。"""
    if level is None or not levels:
        return "down"
    d = str(state.get("ml_dir") or "down")
    if int(level) <= 0:
        d = "down"
    elif int(level) >= len(levels) - 1:
        d = "up"
    state["ml_dir"] = d
    return d


def _ml_note_transition(state, now) -> bool:
    """只在真正启动一次换层时计数；无入口重试不计入，避免假暂停。"""
    last_sw = float(state.get("ml_switch_at") or 0.0)
    if now - last_sw > 20.0:
        state["ml_switch_n"] = 0
    n_sw = int(state.get("ml_switch_n") or 0) + 1
    if n_sw > int(CONFIG.get("multi_layer_max_transitions", 6)):
        log("[多层挂机] 20s 内连续换层过多，暂停切层 5s"
            "（检查下跳点/绳子/瞬移点配置是否成环）")
        state["ml_switch_n"] = 0
        state["ml_pause_until"] = now + 5.0
        return False
    state["ml_switch_n"] = n_sw
    state["ml_switch_at"] = now
    return True


def _dl_block_failed_connector(state, kind, now):
    """把本轮失败的连接器置入短期冷却，返回可见日志文本。"""
    try:
        if kind == "drop":
            item = state.get("dl_drop_used")
            if item is None:
                return None
            key = (round(float(item[0]), 1), round(float(item[1]), 1))
            block_s = _rand_s(CONFIG.get("multi_layer_drop_block_s", (8.0, 15.0)), 10.0)
            state.setdefault("dl_drop_blocked", {})[key] = now + block_s
            return f"下跳点 ({key[0]:.1f},{key[1]:.1f}) 冷却 {block_s:.0f}s"
        if kind == "tp":
            item = state.get("dl_tp_target")
            if not isinstance(item, dict) or item.get("x") is None:
                return None
            key = (round(float(item["x"]), 1), round(float(item["y"]), 1))
            block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
            state.setdefault("dl_tp_blocked", {})[key] = now + block_s
            return f"瞬移点 ({key[0]:.1f},{key[1]:.1f}) 冷却 {block_s:.0f}s"
        item = state.get("dl_active_rope")
        if not isinstance(item, dict) or item.get("x") is None:
            return None
        key = (round(float(item["x"]), 1), round(float(item["top"]), 1),
               round(float(item["bot"]), 1))
        block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
        state.setdefault("dl_rope_blocked", {})[key] = now + block_s
        return f"绳子 X={key[0]:.1f} 冷却 {block_s:.0f}s"
    except (KeyError, TypeError, ValueError):
        return None


def _dual_layer_tick(state, snap, mm, settings, mode: str = "dual_layer") -> None:
    """双层/多层挂机主循环。

    状态机 phase:
      - "IDLE": 待机/寻怪；无怪超时后按下层/上层决定换层方式
      - "MOVE_TO_TP": 下层无怪，走向最近的瞬移点
      - "TP_UP": 在瞬移点按「上 + 瞬移键」，等层判定变成上层
      - "APPROACH": 下层无怪，走向最近的绳子 X
      - "JUMP_SWITCH_DOWN": 在绳子下方，方向键+跳跃抓绳并往上爬
      - "DROP_DOWN": 在上层，原地按住 下+跳跃 下到下层（不再爬绳）
      - "ALIGN": 切换后对齐，等 Y 稳定后回 IDLE

    所有阶段都有超时兜底 + 卡住检测，防止在游戏异常时卡死。
    """
    # === 基础守卫 ===
    if state.get("jc_suppress"):
        _dl_release_dirs(state)
        _z_release(state, "jc 抑制")
        return

    if mm is None or mm.me is None:
        _dl_release_dirs(state)
        _release_inputs(state, "双层挂机：小地图丢失")
        state["dl_phase"] = "IDLE"
        _sleep_cancellable(state, CONFIG["platform_missing_wait"])
        return

    # === 读取多根绳子 / 瞬移点 / 安全区 ===
    ropes = _dl_rope_list(settings)
    tps = _dl_tp_list(settings)
    drops = _dl_drop_list(settings)
    safe_zones = settings.get("safe_zones") or CONFIG.get("dual_layer_safe_zones")
    if not ropes and not tps and not drops:
        # 既没有绳子也没有瞬移点：没有任何换层手段，退回平台巡逻
        _dl_release_dirs(state)
        state["dl_phase"] = "IDLE"
        _platform_patrol_tick(state, snap, mm, settings)
        return

    # 安全区检查已在主循环全局门控里做了，这里不需要重复
    me = mm.me
    me_cx, me_cy = float(me["cx"]), float(me["cy"])
    now = time.monotonic()
    me_h = float(me.get("h") or 6.0)

    # 每帧刷新 realme 先验锚点：爬绳/切层期间这条路径原本不调用先验，
    # 锚点会停留在最后一次攻击判定时的位置；爬完回到平台时锚点早已过时，
    # 表现为"YOLO 明明认到了，脚本过一会才认到主角色"。
    # 这里只让它更新锚点，返回值不驱动任何动作。
    try:
        # 爬绳/切层期间也要读模型姿态，否则到顶判定用的姿态会停在爬绳前的旧值。
        _update_realme_facing_model(state, snap)
        _realme_prior_filter(
            state, snap,
            _outer_class_dets(snap, REALME,
                              CONFIG.get("realme_attack_min_conf", 0.30)),
            mm)
    except Exception:
        pass

    # 当前绳子：切层阶段用进入时锁定的那根；待机时取水平最近的一根
    _rope_info = None                      # (metrics, region, |dx|)
    _xtol = max(float(CONFIG.get("dual_layer_rope_arrive_px", 6.0)), 6.0)
    for r in ropes:
        m = _dl_rope_metrics(r)
        if m is None:
            continue
        reg = _dl_rope_region(me_cx, me_cy, me_h, m["x"], m["top"],
                              m["bot"], _xtol)
        d = abs(me_cx - m["x"])
        if _rope_info is None or d < _rope_info[2]:
            _rope_info = (m, reg, d)
    # 物理最近绳独立保留：切层阶段 _rope_info 会被目标绳覆盖，但"角色是否
    # 正挂在绳上"必须看真实最近绳，否则挂在 A 绳、目标是 B 绳时会误判在平台。
    _physical_rope_info = _rope_info
    _active_m = state.get("dl_active_rope")
    if isinstance(_active_m, dict) and _active_m.get("x") is not None:
        _rope_info = (_active_m,
                      _dl_rope_region(me_cx, me_cy, me_h, _active_m["x"],
                                      _active_m["top"], _active_m["bot"], _xtol),
                      0.0)
    _rope_region_now = (_physical_rope_info[1] if _physical_rope_info
                        else "below")

    # === 诊断：小地图实际帧率（每 10s 一次；直接 log，不受 log_verbose 控制） ===
    _mm_seq_now = getattr(mm, "seq", None)
    _mm_fps = float(state.get("dl_mm_fps") or 0.0)
    if _mm_seq_now is not None and _mm_seq_now != state.get("dl_dbg_mm_seq"):
        state["dl_dbg_mm_seq"] = _mm_seq_now
        state["dl_dbg_mm_frames"] = int(state.get("dl_dbg_mm_frames") or 0) + 1
        # 实时帧率估计（EMA）：起跳的延迟补偿与对齐窗口按它自适应。
        # 11FPS 时一帧 90ms，补偿必须多算"一帧采样延迟"，否则永远慢一帧。
        _seq_at = state.get("dl_mm_seq_at")
        if _seq_at is not None:
            _dt = now - float(_seq_at)
            if 0.02 <= _dt <= 1.0:
                _fps_now = 1.0 / _dt
                _mm_fps = (0.8 * _mm_fps + 0.2 * _fps_now) if _mm_fps > 0 else _fps_now
                state["dl_mm_fps"] = _mm_fps
        state["dl_mm_seq_at"] = now
        _mm_t0 = state.get("dl_dbg_mm_t0")
        if _mm_t0 is None:
            state["dl_dbg_mm_t0"] = now
        elif now - _mm_t0 >= 10.0:
            _fps10 = state["dl_dbg_mm_frames"] / max(0.001, now - _mm_t0)
            log(f"[双层挂机][诊断] 小地图实际 {_fps10:.1f} FPS"
                f"（{state['dl_dbg_mm_frames']} 帧 / {now - _mm_t0:.1f}s）")
            state["dl_dbg_mm_t0"] = now
            state["dl_dbg_mm_frames"] = 0

    # 帧间隔：起跳延迟补偿/对齐窗口按它自适应；帧率还没估出来时按 0 处理。
    _mm_frame_dt = (1.0 / _mm_fps) if _mm_fps >= 3.0 else 0.0
    _mm_frame_dt = min(0.35, _mm_frame_dt)

    # === 诊断：起跳后 1s 内逐帧打印 Y，判断是"跳不上去"还是"抓住了又掉" ===
    _dbg_until = state.get("dl_dbg_jump_until")
    if _dbg_until is not None:
        if now > _dbg_until:
            state["dl_dbg_jump_until"] = None
        else:
            # 逐帧打印太吵：同一轮里按间隔节流，只留少量采样点
            _diag_gap = float(CONFIG.get("dual_layer_jump_diag_interval_s", 0.3))
            if now - float(state.get("dl_dbg_jump_log_at") or 0.0) >= _diag_gap:
                state["dl_dbg_jump_log_at"] = now
                _jfy = state.get("dl_dbg_jump_y0")
                _rise_px = (float(_jfy) - me_cy) if _jfy is not None else 0.0
                _rm = _rope_info[0] if _rope_info else None
                log(f"[双层挂机][诊断] 跳后帧"
                    f" t={now - float(state.get('dl_dbg_jump_t0') or now):.2f}s"
                    f" me=({me_cx:.1f},{me_cy:.1f}) rise={_rise_px:+.1f}px"
                    f" rope_top={(_rm['top'] if _rm else -1):.1f}"
                    f" rope_bot={(_rm['bot'] if _rm else -1):.1f}"
                    f" latched={1 if state.get('dl_climb_latched') else 0}"
                    f" phase={state.get('dl_phase')}")
    # 当前层：优先按安全区 Y 判定（用户口径），没有安全区时退回绳子几何；
    # 连续 N 个新小地图帧一致才真正切换，避免边界处来回跳。
    layer_raw = _dl_layer(me_cy, safe_zones, ropes)
    if layer_raw is None and ropes:
        layer_raw = ("upper" if _rope_region_now == "above"
                     else "lower" if _rope_region_now == "below" else None)
    if layer_raw is None and tps and _rope_region_now != "climbing":
        # 没有安全区也没有绳子：瞬移点默认在下层，用最近点的 Y 反推当前层
        near_tp = min(tps, key=lambda p: abs(float(p.get("x", 0.0)) - me_cx))
        layer_raw = ("upper"
                     if me_cy < float(near_tp.get("y", me_cy)) - 15.0
                     else "lower")
    if not safe_zones and not state.get("dl_warned_no_zone"):
        state["dl_warned_no_zone"] = True
        log("[双层挂机] 未配置安全区：判层只能靠绳子/瞬移点推断，"
            "建议上层和下层各画一个安全区")
    layer = _dl_update_layer(state, layer_raw, mm) if layer_raw else None

    # === 多层挂机：层级表 + 当前层号（0.5s 滞回，避免边界抖动） ===
    ml_levels = []
    ml_level = None
    if mode == "multi_layer":
        ml_levels = _ml_levels(settings, drops, ropes, tps)
        if ml_levels and not state.get("ml_levels_logged"):
            state["ml_levels_logged"] = True
            _desc = "，".join(
                f"第{lv['id']}层[{lv['y_min']:.0f}~{lv['y_max']:.0f}]"
                for lv in ml_levels)
            log(f"[多层挂机] 层级表：{_desc}")
        if ml_levels:
            _lvl_raw = _ml_level_of(me_cy, ml_levels)
            if _lvl_raw is not None:
                if _lvl_raw == state.get("ml_level"):
                    state["ml_level_pending"] = None
                    state["ml_level_since"] = None
                elif state.get("ml_level_pending") == _lvl_raw:
                    if now - float(state.get("ml_level_since") or now) >= 0.5:
                        _old_lvl = state.get("ml_level")
                        state["ml_level"] = _lvl_raw
                        state["ml_level_pending"] = None
                        state["ml_level_since"] = None
                        if _old_lvl is not None:
                            log(f"[多层挂机] 层号变化：{_old_lvl} → {_lvl_raw}"
                                f"（me_cy={me_cy:.1f}）")
                else:
                    state["ml_level_pending"] = _lvl_raw
                    state["ml_level_since"] = now
            ml_level = state.get("ml_level")

    # IDLE 寻怪；切层阶段若攻击范围内出现新怪，会被 _dl_interrupt_for_fight 打断回 IDLE，
    # 避免“旁边刷怪了还在走向瞬移点/绳子”的机器人行为。
    idle_wait_s = float(CONFIG.get("dual_layer_idle_wait_s", 5.0))
    phase = state.get("dl_phase") or "IDLE"
    # 爬绳与到顶对齐期间，realme 可能因爬绳姿态持续低检出；未检出计时不能
    # 跨阶段累积，否则一回到 IDLE 就会立即触发强制换层、再次打断下绳。
    if phase in ("JUMP_SWITCH_DOWN", "ALIGN") or state.get("dl_climb_latched"):
        state["dl_rm_missing_since"] = None
    patrol_delta, patrol_meta = None, {}
    rm_missing_switch = False
    if phase == "IDLE":
        patrol_delta, patrol_meta = _patrol_target(snap, state, mm, settings)
        # 寻怪矩形内没目标时，再看一眼同层更远的怪：有就继续追，
        # 不要直接走向瞬移点/绳子（否则看起来像“瞬移点是边界”）。
        if (patrol_delta is None
                and CONFIG.get("dual_layer_chase_out_of_rect", True)):
            far = _dl_far_same_layer_target(snap, state, patrol_meta)
            if far is not None:
                patrol_delta, patrol_meta = far
                _diag("[双层挂机] 寻怪矩形外有同层目标，继续追")

        # 与平台巡逻共用扫描线站位：边缘怪刚进攻击圈时仍先向最大覆盖点居中。
        # 仅 IDLE 的平台追怪进入这里；爬绳/换层与安全区门控保持原优先级。
        patrol_delta = _combat_screen_group_delta(state, patrol_delta, patrol_meta)

        # === realme 长时间未检出（真值）→ 计时，超过阈值强制换层 ===
        # 只认真值：记忆/兜底位置不算检出，否则会一直用旧位置空打，永远不换层。
        # 另外必须“有新识别帧”才累计：推理卡住（例如 0 FPS）时没有新帧，
        # 只是没数据而不是没检出，不能据此强制换层。
        # 爬绳/挂绳时姿态检出率天然偏低，不能把 realme 未检出当成换层依据。
        # 物理挂绳由后续分支继续爬到顶；这里只清计时，禁止强制换层。
        _phys_hanging = bool(
            _physical_rope_info is not None
            and _physical_rope_info[1] == "climbing"
            and abs(me_cx - float(_physical_rope_info[0]["x"]))
            <= float(CONFIG.get("dual_layer_climb_x_tol_px", 3.0)))
        _climb_busy = bool(state.get("dl_climb_latched")) or _phys_hanging
        rm_switch_s = _jit_s(state, "rm_switch",
                             CONFIG.get("dual_layer_realme_missing_switch_s", 10.0),
                             10.0, seed=state.get("dl_rm_missing_since"))
        # 累计丢帧兜底：判定区里有怪时真值会反复“丢一下、回一下”，
        # 连续 6~10s 的阈值永远凑不满。这里在滑动窗口内累计丢失时长。
        _acc_win = max(1.0, float(CONFIG.get("dual_layer_realme_missing_window_s", 30.0)))
        _acc_need = max(0.5, float(CONFIG.get("dual_layer_realme_missing_accum_s", 8.0)))
        _tick_prev = state.get("dl_rm_acc_tick")
        _tick_dt = min(0.5, max(0.0, now - float(_tick_prev))) if _tick_prev is not None else 0.0
        state["dl_rm_acc_tick"] = now
        _win0 = state.get("dl_rm_acc_window")
        if _win0 is None or now - float(_win0) >= _acc_win:
            state["dl_rm_acc_window"] = now
            state["dl_rm_acc"] = 0.0
        if patrol_meta.get("truth") or _climb_busy:
            state["dl_rm_missing_since"] = None
        else:
            # 不再因为“小地图没有新帧”而无限暂停未检出计时：识别链路停更时
            # 同样会饿死主角。实测 20:07 外层 realme 连续丢失 38s、小地图 seq
            # 也不更新，两套计时同时被冻结，角色站着不动直到看门狗报 60s 没攻击。
            # 这里只按真实时间累计，连续丢满阈值就强制换层。
            if state.get("dl_rm_missing_since") is None:
                state["dl_rm_missing_since"] = now
            state["dl_rm_acc"] = float(state.get("dl_rm_acc") or 0.0) + _tick_dt
        _rm_since = state.get("dl_rm_missing_since")
        rm_missing_dur = (now - float(_rm_since)) if _rm_since is not None else 0.0
        rm_missing_acc = float(state.get("dl_rm_acc") or 0.0)
        rm_missing_switch = (rm_missing_dur >= rm_switch_s
                             or rm_missing_acc >= _acc_need)

    if (phase == "IDLE" and patrol_delta is not None
            and not state.get("jc_suppress") and not rm_missing_switch):
        # 注意：无怪计时不能在这里无条件清零。改成“边框相交”后，寻怪矩形里
        # 总有怪（很多是够不着/在另一层/被边界挡住），每帧都清零会让 5 秒
        # 切层计时永远攒不满 → 不换层。现在只在“真的在打/真的能走过去”时清零。
        # 如果角色在绳子上 → 有怪也先爬绳子
        if _rope_region_now == "climbing":
            pass  # 不 return，继续往下走绳子解析代码
        else:
            # 角色已在平台上：远则走过去，近则原地打
            rope_x = _rope_info[0]["x"] if _rope_info else None

            dx, dy, dist = (float(patrol_delta[0]), float(patrol_delta[1]),
                            float(patrol_delta[2]))
            # dx = realme.x - monster.x（和 _patrol_target 返回一致）
            # dx > 0 → 怪物在左 → 走 left；dx < 0 → 怪物在右 → 走 right
            walk_dir = "left" if dx > 0 else ("right" if dx < 0 else None)
            blocked = False
            pull_frozen = False
            block_reason = ""

            # === 安全区边界门控 ===
            # 核心逻辑：算 me_cx 到安全区边缘还有多少小地图像素余量
            # 如果走方向的余量 < 20px（足够走过去打怪+退回）→ 不让走
            if walk_dir is not None and safe_zones:
                # --- 拉回冷却：刚被全局门控从某一侧拉回 → 1 秒内只冻结“朝那一侧走”，
                # 防止边缘拉锯；反方向（往区内/另一侧）有怪照常追。 ---
                pull_until = state.get("safety_pull_until", 0.0)
                if now < pull_until and walk_dir == state.get("safety_pull_block_dir"):
                    blocked = True
                    pull_frozen = True
                    remaining = pull_until - now
                    block_reason = f"刚被安全区拉回，冻结往{walk_dir} {remaining:.1f}s"
                else:
                    # 按当前所在层的 Y 取该层安全区的 X 范围（两层边界不同，
                    # 不能简单取并集，否则下层会按上层的更宽边界多走一段）。
                    min_left, max_right = _safe_zone_x_range(safe_zones, me_cy)
                    if min_left is None or max_right is None:
                        min_left, max_right = float("-inf"), float("inf")

                    # me_cx 在本层安全区内吗
                    in_zone = min_left <= me_cx <= max_right
                    if not in_zone:
                        blocked = True
                        block_reason = f"黄菱形已在安全区外 (me_cx={me_cx:.1f}, zone=[{min_left:.0f}-{max_right:.0f}])"
                    else:
                        # 算走方向的余量
                        # 走方向的边界余量：原来固定 20px 太宽——绳子在 x≈45，
                        # 离最左边界 31 只有 14px，导致角色一到绳子就拒绝往左追怪。
                        # 现在改成 5px（可配），只挡“走到边界上”的情况，
                        # 真正的越界由全局安全区门控 + 4px 提前回走兜底。
                        min_margin_px = float(CONFIG.get("dual_layer_patrol_edge_margin_px", 0.0))
                        if walk_dir == "left":
                            margin_left = me_cx - min_left
                            if margin_left < min_margin_px:
                                blocked = True
                                block_reason = f"左边界余量不足 ({margin_left:.1f}px < {min_margin_px}px)"
                        else:  # right
                            margin_right = max_right - me_cx
                            if margin_right < min_margin_px:
                                blocked = True
                                block_reason = f"右边界余量不足 ({margin_right:.1f}px < {min_margin_px}px)"
            # 没画安全区时不做任何左右边界限制：没有可信的平台边界，
            # 用绳子 X 造虚拟墙会把角色困在绳子附近，出现“有怪不打”。
            # 越界风险交给“追击 3s 无位移 → 拉黑换层”和掉层判定兜底。

            if blocked:
                has, why, mbox, rbox, _detail = _attack_probe(snap, state, mm, False)
                _dl_release_dirs(state)
                _release_dir(state, f"双层挂机：{block_reason}")
                state["dl_phase"] = "IDLE"
                if has:
                    state["dl_no_monster_since"] = None   # 真的在打 → 清零
                    _attack_cycle(state, why, snap, mbox, rbox)
                    return
                _z_release(state, "双层挂机：目标不在攻击范围")
                if pull_frozen:
                    # 安全区拉回后的短暂冻结只是等待，不应把目标拉黑。
                    return
                # 不可达且打不到的目标不能阻断无怪计时：短暂拉黑并落到 IDLE，
                # 让其他候选或正常的无怪切层逻辑接管。
                lock = state.get("patrol_lock") or {}
                skip_box = patrol_meta.get("box") or lock.get("box")
                skip_s = max(3.0, idle_wait_s + 1.0)
                if skip_box is not None:
                    _patrol_skip_add(state, skip_box, skip_s)
                _patrol_clear_lock(state, f"双层挂机：目标不可达（{block_reason}）")
                _diag(f"[双层挂机] 目标不可达且不在攻击范围，暂停追赶 {skip_s:.1f}s：{block_reason}")
                patrol_delta = None
            else:
                # 怪物在可走范围内 → 先试「方向键+瞬移键」接近，再普通走位
                # 目标在 realme 上方且黄点 X 卡住不动 → 朝目标方向 + 跳跃尝试上平台
                if _upjump_try(state, snap, mm, settings):
                    state["dl_no_monster_since"] = None
                    state["dl_chase_cx"] = None
                    state["dl_chase_at"] = None
                    _dl_release_dirs(state)
                    return
                _dx_abs = abs(float(patrol_delta[0] or 0.0))
                _enter_px = max(1.0, float(CONFIG.get(
                    "platform_hold_enter_px", 3.0)))
                _probe_hit = bool((state.get("probe") or (False,))[0])
                # 目标在正上/正下方（dx≈0）且打不到时，“接近”无法产生任何动作，
                # 不能算“在追”，否则会一直清零无怪计时 → 原地冻结、永不换层。
                _actable = (_dx_abs >= _enter_px or _probe_hit)
                # 追击无进展：3s 内 me_cx 变化 <1px → 目标实际不可达
                _chase_stall = False
                if _actable:
                    _last_cx = state.get("dl_chase_cx")
                    if (_last_cx is None
                            or abs(me_cx - float(_last_cx)) >= 1.0):
                        state["dl_chase_cx"] = me_cx
                        state["dl_chase_at"] = now
                    elif now - float(state.get("dl_chase_at") or now) >= 3.0:
                        _chase_stall = True
                        _skip_box = (patrol_meta.get("box")
                                     or (state.get("patrol_lock") or {}).get("box"))
                        if _skip_box is not None:
                            _patrol_skip_add(state, _skip_box, 3.0)
                        _patrol_clear_lock(state, "双层挂机：追击 3s 无位移")
                        log("[双层挂机] 追击 3s 角色没有移动（dx≈0 或受阻），"
                            "拉黑该目标 3s，准备换层")
                if _chase_stall or not _actable:
                    # 目标不可行动：不清零无怪计时、也不 return，
                    # 交给后面的“无怪计时 → 切层”逻辑，避免原地冻结。
                    state["dl_chase_cx"] = None
                    state["dl_chase_at"] = None
                    _dl_release_dirs(state)
                    _z_release(state, "双层挂机：目标不可行动")
                    patrol_delta = None
                else:
                    state["dl_no_monster_since"] = None   # 真的在追 → 清零
                    state["dl_idle_wait_eff"] = None
                    state["dl_hesitate_until"] = None
                    if CONFIG.get("dual_layer_chase_teleport", True):
                        # 先强制重算本帧攻击判定（probe_key 置空），再交给瞬移判定：
                        # _patrol_teleport_tick 会据此保证“攻击范围内已有怪就不瞬移”，
                        # 避免为了追远处目标把身边能打的怪丢下。
                        state["probe_key"] = None
                        try:
                            _attack_probe(snap, state, mm, False)
                        except Exception:
                            pass
                        dx_tp = float(patrol_delta[0] or 0.0)
                        if (_dl_tp_margin_ok(safe_zones, me_cx, me_cy, dx_tp)
                                and _patrol_teleport_tick(
                                    state, patrol_delta, getattr(mm, "seq", None),
                                    patrol_meta.get("box"), settings)):
                            _dl_release_dirs(state)
                            return
                    _dl_release_dirs(state)
                    state["dl_phase"] = "IDLE"
                    _platform_tick(state, snap, mm, settings, patrol_delta=patrol_delta)
                    return

    # === 无怪：进入双层挂机状态机 ===
    _release_dir(state, "双层挂机接管方向键")
    _z_release(state, "双层挂机：无怪")

    # 当前绳子端点属性（切层阶段用；没有绳子时为 None）
    if _rope_info is not None:
        _m = _rope_info[0]
        rope_x = _m["x"]
        top_y = _m["top"]
        bot_y = _m["bot"]
        mid_y = (top_y + bot_y) / 2.0
    else:
        rope_x = top_y = bot_y = mid_y = None
    # 原地 下+跳 换层时不做绳子几何对齐（可能落在绳子 X 之外）
    if state.get("dl_drop_no_rope"):
        rope_x = top_y = bot_y = mid_y = None

    # 黄菱形高度：用边缘而非中心点判定爬绳到达
    me_box = getattr(mm, "me", None) or {}
    me_h = float(me_box.get("h") or 6.0)     # 默认 6px（实际 3~10px）
    me_bottom = me_cy + me_h / 2.0           # 菱形下边缘 Y
    me_top    = me_cy - me_h / 2.0           # 菱形上边缘 Y
    arrive_px = float(CONFIG.get("dual_layer_rope_arrive_px", 6.0))
    y_tol = float(CONFIG.get("dual_layer_rope_y_tolerance", 4.0))

    # 在绳子上判定：菱形边缘和绳子端点有重叠
    rope_region = _rope_info[1] if _rope_info else "below"
    # 已挂在绳子上（含爬绳锁存）时，本帧任何跳跃都必须禁止：在绳子上按跳=主动下绳。
    # 例外：下跳阶段（DROP_DOWN / MOVE_TO_DROP）且并未真正锁存时，落点贴着绳子
    # 会被几何判定成 climbing；若仍禁跳，下+跳永远发不出去，角色原地卡到超时。
    _in_drop_phase = state.get("dl_phase") in ("DROP_DOWN", "MOVE_TO_DROP")
    # “在绳上”必须 X 也贴近绳子：只看 Y 会把站在绳旁/平台的角色也算成已抓住，
    # 于是只按 up、不纠偏，Y 永远不动，最后被停滞逻辑判失败。
    _climb_x_tol = float(CONFIG.get("dual_layer_climb_x_tol_px", 3.0))
    _climb_x_ok = (rope_x is not None
                   and abs(me_cx - float(rope_x)) <= _climb_x_tol)
    state["dl_on_rope"] = bool(
        state.get("dl_climb_latched")
        or (rope_region == "climbing" and _climb_x_ok and not _in_drop_phase))
    on_rope = bool(
        _rope_info is not None and rope_x is not None
        and rope_region == "climbing"
        and _climb_x_ok
        and abs(me_cx - rope_x) <= arrive_px)

    phase = state.get("dl_phase") or "IDLE"
    if phase != "ALIGN":
        state.pop("dl_align_samples", None)

    # 超时 / 卡住 参数
    jump_timeout_s = _jit_s(state, "jump_timeout",
                            CONFIG.get("dual_layer_jump_timeout_s", 25.0), 25.0)
    stuck_y_window_s = float(CONFIG.get("dual_layer_stuck_y_window_s", 1.5))
    stuck_y_min_px = float(CONFIG.get("dual_layer_stuck_y_min_px", 2.0))
    align_timeout_s = float(CONFIG.get("dual_layer_align_timeout_s", 10.0))
    if CONFIG.get("human_enabled", False):
        align_timeout_s *= random.uniform(0.9, 1.1)
    stable_y_tol = float(CONFIG.get("dual_layer_y_stable_tol_px", 2.5))

    # IDLE 阶段：先处理"角色在绳子上"的情况 → 必须先爬到平台，再打怪
    if phase == "IDLE":
        _dl_release_dirs(state)

        # 如果角色在绳子上（climbing：中心在绳子 Y 范围内 + X 对齐绳子），
        # 不管有没有怪都先爬到平台站稳，防止角色卡在绳子上一直打怪。
        # 上层→下层已改成原地「下+跳」，所以卡在绳上统一先往上爬到上层。
        # 例外：当前高度正好是某个下跳点所在层，说明是站在平台上（绳子
        # 几何把平台也算进 Y 范围），此时应该继续下跳而不是往上爬。
        at_drop_level = False
        if drops:
            _cpy = float(CONFIG.get("dual_layer_drop_chain_py", 12.0))
            _cpx = float(CONFIG.get("dual_layer_drop_stand_px", 20.0))
            for _dp in drops:
                try:
                    # 必须 X、Y 都贴近才算“站在下跳点”：
                    # 只比 Y 会把挂在绳子上、恰好同高的角色误判成站在平台，
                    # 从而不走爬绳分支、转去下跳（从绳上跳下去）。
                    if (abs(me_cy - float(_dp["y"])) > _cpy
                            or abs(me_cx - float(_dp["x"])) > _cpx):
                        continue
                    # 绳顶 Y 与下跳点高度常常只差几像素，20px 的 X 容差会把
                    # “正挂在绳上”也算成站在下跳点平台。实测 10:26 角色爬到
                    # 绳顶 (57.7, 32.5)，命中下跳点 (67.2, 33.0)，于是跳过爬绳
                    # 分支、又不肯下跳，零按键静止到看门狗杀脚本。
                    # 贴绳（X 对齐且 Y 在绳段内）一律按挂绳优先，先爬完当前绳。
                    _hang_geo = (
                        rope_x is not None and top_y is not None
                        and bot_y is not None
                        and abs(me_cx - float(rope_x)) <= _climb_x_tol
                        and (float(top_y) - y_tol) <= me_cy <= (float(bot_y) + y_tol))
                    if _hang_geo:
                        continue
                    at_drop_level = True
                    break
                except (TypeError, ValueError, KeyError):
                    continue
        # “在绳上”必须 X 也对齐（_climb_x_ok，X差<=climb_x_tol_px）：
        # 只看 rope_region(Y范围) 会把离绳 7~11px、被起跳推偏的角色也算成在绳上，
        # 于是 15s 超时回 IDLE 的同一帧又被拉回 JUMP_SWITCH_DOWN，死循环按住 up
        # 把角色推出当前地图（实测 realme 检出掉到 0%、小地图黄菱形丢失）。
        # 挂绳判断必须基于物理最近绳，而不是当前目标绳。若目标已切到 B 绳、
        # 角色实际还挂在 A 绳，先把 _rope_info 切回 A 并爬完它；否则会用 B 的
        # 水平误差起跳/走位，而挂绳时左右键无效，最终原地卡死。
        _hang_m = None
        if (_physical_rope_info is not None
                and _physical_rope_info[1] == "climbing"):
            _candidate_m = _physical_rope_info[0]
            if abs(me_cx - float(_candidate_m["x"])) <= _climb_x_tol:
                _hang_m = _candidate_m
        if _hang_m is not None and not at_drop_level:
            _old_active = state.get("dl_active_rope")
            if (isinstance(_old_active, dict)
                    and _old_active.get("x") is not None
                    and abs(float(_old_active["x"]) - float(_hang_m["x"])) > 0.5):
                log(f"[双层挂机] 实际挂在非目标绳 X={float(_hang_m['x']):.1f}，"
                    "先爬当前绳到顶下绳，再重新选入口")
            _rope_info = _physical_rope_info
            rope_x = _hang_m["x"]
            top_y = _hang_m["top"]
            bot_y = _hang_m["bot"]
            mid_y = (top_y + bot_y) / 2.0
            rope_region = "climbing"
            state["dl_rm_missing_since"] = None
            # 黑名单只阻止重新选择该入口；角色已经物理挂绳时，左右键通常无效，
            # 不能靠横移离绳。继续爬当前绳到顶再下绳，且保留停滞重发计数，
            # 避免每次回 IDLE 都重置次数后无限爬一根失效绳。
            _rb = state.get("dl_rope_blocked") or {}
            _rb_key = None
            if rope_x is not None and top_y is not None and bot_y is not None:
                _rb_key = (round(float(rope_x), 1), round(float(top_y), 1),
                           round(float(bot_y), 1))
            if _rb_key is not None and now < float(_rb.get(_rb_key) or 0.0):
                if now - float(state.get("dl_blocked_hang_log_at") or 0.0) >= 3.0:
                    state["dl_blocked_hang_log_at"] = now
                    log(f"[双层挂机] 当前仍挂在冷却绳 X={float(rope_x):.1f}，"
                        "横移无法离绳，先爬当前绳到顶下绳")
            _patrol_clear_lock(state, "双层挂机：绳上先完成切层")
            state["dl_drop_no_rope"] = False
            state["dl_dismount_done"] = False
            state["dl_active_rope"] = {
                "x": rope_x, "top": top_y, "bot": bot_y}
            _dl_release_dirs(state)
            if state.get("dl_phase") != "JUMP_SWITCH_DOWN":
                log("[双层挂机] IDLE 但在绳子上，先往上爬到上层平台再打怪")
            state["dl_phase"] = "JUMP_SWITCH_DOWN"
            state["dl_stuck_first_y"] = None
            state["dl_stuck_first_at"] = None
            state["dl_jump_cooldown_until"] = 0.0
            state["dl_grab_fail_since"] = None
            state["dl_grab_start_y"] = None
            state["dl_climb_latched"] = False
            state["dl_climb_saw_mid"] = False
            state["dl_mid_off_since"] = None
            state["dl_climb_off_since"] = None
            state["dl_climb_confirm"] = 0
            state["dl_climb_last_seq"] = None
            state["dl_grab_rose_confirm"] = 0
            state["dl_grab_rose_last_seq"] = None
            state["dl_grab_cycle"] = 0
            state["dl_grab_backoff_count"] = 0
            state["dl_grab_backoff_until"] = 0.0
            state["dl_switch_from_y"] = me_cy
            state["dl_outside_sweet_since"] = None   # 甜点外计时：进入时还没走
            state["dl_sweet_zone"] = None            # 甜区滞回状态：进入时按实测误差重新归区
            state["dl_sweet_hold_since"] = None      # 松手静置计时：进入时清零
            state["dl_force_brake_at"] = None        # 超时刹车计时：进入时清零
            state["dl_phase_enter_at"] = now
            phase = state["dl_phase"]
            return

        # 平台上的寻怪与攻击已在函数前段统一处理；这里只累计无有效目标时间，
        # 避免第二条寻怪分支重复选目标、再次阻断计时。
        # 没怪 → 开始计时。但若本帧连玩家 realme 框都没有（source=无，
        # 即画面根本看不清），不能据此判“无怪”——暂停计时（保持已累计时长，
        # 不是清零），避免 realme 丢帧时把 5 秒计时反复清零导致永远不换层；
        # realme 真丢满 10s 仍由 rm_missing_switch 兜底切层，不会永久卡住。
        box_usable = patrol_meta.get("realme") is not None
        no_since = state.get("dl_no_monster_since")
        prev_tick = float(state.get("dl_no_monster_tick_at") or now)
        state["dl_no_monster_tick_at"] = now
        if box_usable:
            state["dl_no_monster_freeze_since"] = None
        elif state.get("dl_no_monster_freeze_since") is None:
            state["dl_no_monster_freeze_since"] = now
        # 冻结必须有上限：realme 完全 0 检出时既不换层也不爬绳，会变成永久静止
        # （10:26 停止就是这条 + 绳顶被误判成下跳点叠加）。超过上限后恢复累计，
        # 让“无怪 → 切层”能继续推进。
        _freeze_max = float(CONFIG.get("dual_layer_no_monster_freeze_max_s", 15.0))
        _frozen_long = (
            not box_usable
            and state.get("dl_no_monster_freeze_since") is not None
            and now - float(state["dl_no_monster_freeze_since"]) >= _freeze_max)
        if not box_usable and not _frozen_long:
            # 冻结（暂停）而不是重置：把起点后移同样时长，已累计的等待时间保持不变。
            # 以前写的是 no_since=now，等于每次 realme 丢一帧就把 5 秒计时清零；
            # 实测 realme 检出率只有 50% 左右、几秒一丢，计时永远攒不满 → 不换层。
            if no_since is not None:
                state["dl_no_monster_since"] = (
                    float(no_since) + max(0.0, now - prev_tick))
                no_since = state["dl_no_monster_since"]
            else:
                # 还没开始计时就丢帧：先起个头，避免 None 参与减法
                no_since = now
                state["dl_no_monster_since"] = now
                state["dl_idle_wait_eff"] = _dl_idle_wait_eff(idle_wait_s)
                state["dl_hesitate_until"] = None
        elif no_since is None:
            no_since = now
            state["dl_no_monster_since"] = now
            state["dl_idle_wait_eff"] = _dl_idle_wait_eff(idle_wait_s)
            state["dl_hesitate_until"] = None

        # 刚落地保护期（1.0s）：切完层后原地等一下给怪刷出来的时间
        landed_until = state.get("dl_landed_until")
        if landed_until is not None:
            if now < float(landed_until):
                return
            state["dl_landed_until"] = None
        else:
            landed_at = state.get("dl_landed_at")
            if landed_at is not None and now - landed_at < 1.0:
                return

        # 没怪持续了 idle_wait_eff，或 realme 长时间检不到 → 切层
        no_dur = now - no_since
        wait_eff = float(state.get("dl_idle_wait_eff") or idle_wait_s)
        if (no_dur >= wait_eff or rm_missing_switch):
            # 拟人化：到点后再“犹豫”一小段，不是精确卡点立刻转身
            if (not rm_missing_switch
                    and CONFIG.get("human_enabled", False)):
                hesitate = state.get("dl_hesitate_until")
                if hesitate is None:
                    state["dl_hesitate_until"] = now + _rand_s(
                        CONFIG.get("dual_layer_hesitate_s", (0.1, 0.3)))
                    return
                if now < float(hesitate):
                    return
            # 拟人化：15% 概率再多“懒得动”一次（0.4~1.2s），不是精确卡点转身
            _extra = state.get("dl_extra_until")
            if _extra is not None:
                if now < float(_extra):
                    return
                state["dl_extra_until"] = None
            elif (CONFIG.get("human_enabled", False)
                  and random.random() < float(CONFIG.get(
                      "dual_layer_switch_extra_prob", 0.15))):
                state["dl_extra_until"] = now + _rand_s(
                    CONFIG.get("dual_layer_switch_extra_s", (0.4, 1.2)))
                return
            state["dl_idle_wait_eff"] = None
            state["dl_hesitate_until"] = None
            _patrol_clear_lock(state, "双层挂机：开始切层，清除旧层目标")
            if mode == "multi_layer" and ml_levels:
                # 多层：按层级表路由（到顶转下、到底转上，中间层保持方向）。
                # 暂停期间先返回再写日志，否则 realme 丢失时每帧都刷"强制换层"。
                if now < float(state.get("ml_pause_until") or 0.0):
                    return
            if rm_missing_switch:
                if rm_missing_dur >= rm_switch_s:
                    log(f"[双层挂机] realme 已 {rm_missing_dur:.0f}s 未检出（阈值 {rm_switch_s:.0f}s），强制换层")
                else:
                    log(f"[双层挂机] realme {_acc_win:.0f}s 内累计未检出 {rm_missing_acc:.1f}s"
                        f"（阈值 {_acc_need:.1f}s），强制换层")
                state["dl_rm_missing_since"] = None
                state["dl_rm_acc"] = 0.0
                state["dl_rm_acc_window"] = now
            else:
                log(f"[双层挂机] 寻怪范围内无怪持续 {no_dur:.1f}s（阈值 {wait_eff:.1f}s），切另一侧；"
                    f"切层时 realme={patrol_meta.get('source')} truth={patrol_meta.get('truth')} "
                    f"cands={patrol_meta.get('candidates')} center={patrol_meta.get('realme')}")
            if mode == "multi_layer" and ml_levels:
                _go_down = (_ml_route_dir(state, ml_level, ml_levels) == "down")
                _cur_layer = "upper" if _go_down else "lower"
            else:
                _cur_layer = layer or (
                    "upper" if rope_region == "above" else "lower")
                _go_down = (_cur_layer == "upper")
            if _go_down:
                # 上层→下层：有下跳点就先走到最近的点再 下+跳；没有就原地跳
                near_dp = None
                near_dist = None
                # 多层：优先只选“当前层”的下跳点，避免走到另一层同 X 的点上做无效下跳。
                # 若当前层没有配置点，则退回全部点（保持原行为）。
                _dp_pool = drops
                if mode == "multi_layer" and len(ml_levels) >= 2:
                    _lvl_tol = float(CONFIG.get(
                        "multi_layer_drop_level_tol_py", 15.0))
                    _same_lvl = [dp for dp in _dp_pool
                                 if abs(float(dp["y"]) - me_cy) <= _lvl_tol]
                    if _same_lvl:
                        _dp_pool = _same_lvl
                _drop_blocked = state.get("dl_drop_blocked") or {}
                for _dk in [k for k, until in _drop_blocked.items()
                            if float(until or 0.0) <= now]:
                    _drop_blocked.pop(_dk, None)
                # 必须在同层筛选之后再过滤冷却点，且不能从原始 drops 重新取值，
                # 否则刚拉黑的失败点会被同层候选重新引入。
                _dp_pool = [dp for dp in _dp_pool
                            if now >= float(_drop_blocked.get(
                                (round(float(dp["x"]), 1), round(float(dp["y"]), 1))) or 0.0)]
                if not _dp_pool and drops and mode == "multi_layer":
                    state["dl_no_monster_since"] = None
                    if ml_level is not None and int(ml_level) > 0:
                        state["ml_dir"] = "up"
                        log("[多层挂机] 本层下跳点均在失败冷却中，改为向上寻找入口")
                    elif now - float(state.get("dl_no_route_log_at") or 0.0) >= 3.0:
                        state["dl_no_route_log_at"] = now
                        log("[多层挂机] 顶层下跳点均在失败冷却中，等待冷却结束后重试")
                    return
                if not _dp_pool:
                    _dp_pool = drops
                _dp_cand = []
                for dp in _dp_pool:
                    d = abs(float(dp["x"]) - me_cx)
                    _dp_cand.append((d, dp))
                    if near_dist is None or d < near_dist:
                        near_dp, near_dist = dp, d
                # 拟人化：两个下跳点距离接近时，偶尔不选最近那个
                if CONFIG.get("human_enabled", False) and len(_dp_cand) >= 2:
                    _dp_cand.sort(key=lambda v: v[0])
                    if (abs(_dp_cand[1][0] - _dp_cand[0][0]) <= 12.0
                            and random.random() < float(CONFIG.get(
                                "dual_layer_connector_random_prob", 0.2))):
                        near_dp, near_dist = _dp_cand[1][1], _dp_cand[1][0]
                drop_arrive = float(CONFIG.get("dual_layer_drop_arrive_px", 6.0))
                if mode == "multi_layer" and ml_levels and not _ml_note_transition(state, now):
                    return
                # 新连接器才清零停滞重发次数；IDLE 物理挂绳恢复不会经过这里，
                # 因而同一根失效绳不能借反复回 IDLE 获得无限重试。
                state["dl_rope_stall_recover_n"] = 0
                state["dl_rope_still_since"] = None
                state["dl_rope_still_y"] = None
                if near_dp is not None and float(near_dist) > drop_arrive:
                    state["dl_drop_target"] = {
                        "x": float(near_dp["x"]), "y": float(near_dp["y"]),
                        "at": now}
                    state["dl_phase"] = "MOVE_TO_DROP"
                    state["dl_drop_used"] = (float(near_dp["x"]), float(near_dp["y"]))
                    state["dl_drop_chain"] = 0
                    state["dl_active_rope"] = None
                    state["dl_drop_no_rope"] = True
                    state["dl_drop_shift_until"] = None
                    state["dl_drop_shift_dir"] = None
                    log(f"[双层挂机] 上层无怪 → 走向最近下跳点 "
                        f"({near_dp['x']:.1f},{near_dp['y']:.1f})，"
                        f"距离 {float(near_dist):.1f}px，到位 下+跳跃")
                else:
                    if near_dp is not None:
                        log("[双层挂机] 已在最近下跳点，直接 下+跳跃 下到下层")
                    elif _drop_nowhere_shift(state, ropes, safe_zones, me_cx, me_cy,
                                             layer, now):
                        # 没配下跳点且人正站在绳子上：先横移离绳，本次不跳。
                        state["dl_phase_enter_at"] = now
                        return
                    else:
                        log("[双层挂机] 未配置下跳点，原地按 下+跳跃 下到下层")
                    state["dl_drop_from_layer"] = layer
                    state["dl_phase"] = "DROP_DOWN"
                    state["dl_prepare_first_y"] = me_cy
                    state["dl_prepare_jumps"] = 0
                    state["dl_prepare_down_at"] = None
                    state["dl_active_rope"] = None
                    state["dl_drop_no_rope"] = True
                    state["dl_drop_shift_until"] = None
                    state["dl_drop_shift_dir"] = None
                    state["dl_switch_from_y"] = me_cy
                    state["dl_drop_used"] = (
                        (float(near_dp["x"]), float(near_dp["y"]))
                        if near_dp is not None else None)
                    state["dl_drop_chain"] = 0
                state["dl_phase_enter_at"] = now
            else:
                # 多层挂机向上切层：把当前层上边界传入选绳过滤，
                # 避免把"整根都在本层内"的短绳当成向上入口（会原地跳）。
                _up_bound = None
                if mode == "multi_layer" and ml_levels and ml_level is not None:
                    try:
                        _up_bound = float(ml_levels[int(ml_level)]["y_min"])
                    except (KeyError, IndexError, TypeError, ValueError):
                        _up_bound = None
                best = _dl_pick_transition(state, me_cx, me_cy, tps, ropes, now,
                                           up_bound=_up_bound)
                if best is not None:
                    state["dl_no_route_since"] = None
                if best is None:
                    # 自动层表可能与真实地图不一致：严格跨层过滤全部拒绝时，
                    # 先放宽层边界选最近可抓入口，避免最底层被方向锁死。
                    best = _dl_pick_transition(state, me_cx, me_cy, tps, ropes, now,
                                               up_bound=None)
                    if best is not None:
                        state["dl_no_route_since"] = None
                        log("[多层挂机] 严格层边界下无合格入口，"
                            "改用最近可抓绳/瞬移点兜底（请核对层级表）")
                if best is None:
                    no_route_at = state.get("dl_no_route_since")
                    if no_route_at is None:
                        no_route_at = now
                        state["dl_no_route_since"] = now
                    recover_s = float(CONFIG.get("multi_layer_no_route_recover_s", 10.0))
                    if now - float(no_route_at) >= recover_s:
                        # 所有入口可能都被短期黑名单盖住；持续无路线时清一次，
                        # 否则“失败→拉黑→无入口→继续失败”会永久自锁。
                        state["dl_tp_blocked"] = {}
                        state["dl_rope_blocked"] = {}
                        state["dl_no_route_since"] = now
                        best = _dl_pick_transition(state, me_cx, me_cy, tps, ropes, now,
                                                   up_bound=None)
                        if best is not None:
                            log("[多层挂机] 持续无可用入口，已清空入口黑名单并重试")
                    if best is None:
                        if now - float(state.get("dl_no_route_log_at") or 0.0) >= 3.0:
                            state["dl_no_route_log_at"] = now
                            log(f"[多层挂机] 无可用换层入口：层号={ml_level} "
                                f"方向={state.get('ml_dir')} 位置=({me_cx:.1f},{me_cy:.1f}) "
                                f"绳={len(ropes)} 瞬移={len(tps)}；持续 {now - float(no_route_at):.0f}s")
                        if (mode == "multi_layer" and ml_level is not None
                                and ml_levels
                                and int(ml_level) < len(ml_levels) - 1):
                            state["ml_dir"] = "down"
                            log("[多层挂机] 当前层没有可用的向上入口（绳子/瞬移点），"
                                "改为向下换层")
                            return
                        state["dl_no_monster_since"] = None
                        return
                if mode == "multi_layer" and ml_levels and not _ml_note_transition(state, now):
                    return
                # 新连接器才清零停滞重发次数；IDLE 物理挂绳恢复不会经过这里，
                # 因而同一根失效绳不能借反复回 IDLE 获得无限重试。
                state["dl_rope_stall_recover_n"] = 0
                state["dl_rope_still_since"] = None
                state["dl_rope_still_y"] = None
                _dist, _kind, _item, _ = best
                if _kind == "tp":
                    state["dl_active_rope"] = None
                    state["dl_drop_no_rope"] = False
                    _tx = float(_item["x"])
                    _aj = float(CONFIG.get("dual_layer_tp_arrive_jitter_px", 2.0))
                    state["dl_tp_target"] = {
                        "x": _tx, "y": float(_item["y"]),
                        "aim_x": (_tx + random.uniform(-_aj, _aj)
                                  if CONFIG.get("human_enabled", False) else _tx),
                        "tries": 0, "since": now}
                    state["dl_phase"] = "MOVE_TO_TP"
                    log(f"[双层挂机] 下层无怪 → 走向最近瞬移点 "
                        f"({_item['x']:.1f},{_item['y']:.1f})，距离 {_dist:.1f}px，"
                        f"到位按 上+{str(CONFIG.get('teleport_key') or 'g').upper()}")
                else:
                    _m = _dl_rope_metrics(_item)
                    state["dl_active_rope"] = _m
                    state["dl_drop_no_rope"] = False
                    state["dl_phase"] = "APPROACH"
                    # 新入口必须重置阶段时间：否则 _dl_move_stuck 会沿用上一轮
                    # 的起点，进入走绳后第一帧就判“1.2s 没位移”直接放弃。
                    state["dl_phase_enter_at"] = now
                    state["dl_move_token"] = None
                    log(f"[双层挂机] 下层无怪 → 走向最近绳子 X={_m['x']:.1f}，"
                        f"距离 {_dist:.1f}px，到位跳起抓绳爬上去")
                state["dl_switch_from_y"] = me_cy
                state["dl_phase_enter_at"] = now
            # 重置切层相关
            state["dl_y_stable_start"] = None
            state["dl_last_rm_y"] = None
            state["dl_jump_cooldown_until"] = 0.0
            state["dl_stuck_first_y"] = None
            state["dl_stuck_first_at"] = None
            state["dl_no_monster_since"] = None
            state["dl_landed_at"] = None
            state["dl_rm_missing_since"] = None
            phase = state["dl_phase"]
        else:
            # 没怪但还没到阈值 → 继续等
            return

    # 切层状态机一旦启动，必须爬完绳子到上下平台。
    # 不再允许寻怪打断——否则 IDLE climbing 强制爬绳又把它拉回切层，死循环。

    # --- 通用超时检查（任何非 IDLE 阶段超时强制回 IDLE） ---
    enter_at = state.get("dl_phase_enter_at") or now
    if now - enter_at > jump_timeout_s and phase not in ("ALIGN",):
        log(f"[双层挂机] {phase} 阶段已超过 {jump_timeout_s:.0f}s，强制回 IDLE 重新来")
        # 超时必须冷却本轮连接器，否则回 IDLE 后会立即选回同一失败入口。
        _fail_kind = ("drop" if phase in ("MOVE_TO_DROP", "DROP_DOWN")
                      else ("tp" if phase in ("MOVE_TO_TP", "TP_UP") else "rope"))
        _failed_connector = _dl_block_failed_connector(state, _fail_kind, now)
        if _failed_connector:
            log(f"[双层挂机] {phase} 超时未生效，{_failed_connector}")
        _dl_release_dirs(state)
        state["dl_phase"] = "IDLE"
        state["dl_prepare_jumps"] = 0
        state["dl_y_stable_count"] = 0
        state["dl_last_rm_y"] = None
        state["dl_jump_cooldown_until"] = 0.0
        state["dl_stuck_first_y"] = None
        state["dl_stuck_first_at"] = None
        state["dl_grab_fail_since"] = None
        state["dl_grab_start_y"] = None
        state["dl_climb_latched"] = False
        state["dl_climb_off_since"] = None
        state["dl_grab_rose_confirm"] = 0
        state["dl_grab_rose_last_seq"] = None
        state["dl_grab_cycle"] = 0
        state["dl_grab_backoff_count"] = 0
        state["dl_grab_backoff_until"] = 0.0
        state["dl_switch_from_y"] = None
        state["dl_transition_dir"] = None
        state["dl_tp_target"] = None
        state["dl_drop_target"] = None
        state["dl_drop_used"] = None
        state["dl_active_rope"] = None
        state["dl_rope_still_since"] = None
        state["dl_rope_still_y"] = None
        state["dl_drop_no_rope"] = False
        state["dl_drop_shift_until"] = None
        state["dl_drop_shift_dir"] = None
        state["dl_tp_settle_until"] = None
        state["dl_tp_nudge_until"] = None
        state["dl_idle_wait_eff"] = None
        state["dl_hesitate_until"] = None
        return

    # ============================================================
    # MOVE_TO_DROP: 上层→下层前，先走到最近的下跳点 X
    #   到达后转入 DROP_DOWN 原地 下+跳；超时/被挡则原地跳兜底
    # ============================================================
    if phase == "MOVE_TO_DROP":
        _gap = float(CONFIG.get("dual_layer_interrupt_layer_px", 50.0))
        if _dl_interrupt_for_fight(
                state, snap, mm, now, max_below_px=_gap):
            return
        tgt = state.get("dl_drop_target") or {}

        def _drop_in_place(reason=""):
            _dl_release_dirs(state)
            state["dl_drop_target"] = None
            state["dl_prepare_first_y"] = me_cy
            state["dl_prepare_jumps"] = 0
            state["dl_prepare_down_at"] = None
            state["dl_drop_no_rope"] = True
            state["dl_drop_shift_until"] = None
            state["dl_drop_shift_dir"] = None
            state["dl_switch_from_y"] = me_cy
            state["dl_jump_cooldown_until"] = 0.0
            state["dl_stuck_first_y"] = None
            state["dl_stuck_first_at"] = None
            state["dl_drop_from_layer"] = layer
            state["dl_phase"] = "DROP_DOWN"
            state["dl_phase_enter_at"] = now
            if reason:
                log(f"[双层挂机] 走向下跳点未完成（{reason}），改原地 下+跳跃")

        try:
            tx = float(tgt.get("x"))
        except (TypeError, ValueError):
            _drop_in_place("下跳点无效")
            return
        arrive = float(CONFIG.get("dual_layer_drop_arrive_px", 6.0))
        dx = tx - me_cx
        started = float(tgt.get("at") or now)
        timeout = float(CONFIG.get("dual_layer_drop_walk_timeout_s", 8.0))
        if abs(dx) <= arrive:
            log(f"[双层挂机] 已到下跳点 X={tx:.1f}（me_cx={me_cx:.1f}），开始 下+跳跃")
            _drop_in_place()
            return
        if now - started >= timeout:
            _drop_in_place(f"走到下跳点超时 {timeout:.0f}s")
            return
        _dl_dir_down(state, "right" if dx > 0 else "left")
        _dl_dir_up(state, "left" if dx > 0 else "right")
        _dl_dir_up(state, "up")
        _dl_dir_up(state, "down")
        if _dl_move_stuck(state, "MOVE_TO_DROP", me_cx, now):
            _drop_in_place("被地形挡住")
        return

    # ============================================================
    # ============================================================
    # DROP_DOWN: 在上层，原地按住 down + 跳 下到下层
    #   上层→下层不再走绳子：原地 下+跳，成功看层判定或 Y 明显下移
    # ============================================================
    if phase == "DROP_DOWN":
        # 强制清残留锁绳：上层下跳的语义就是“主动下绳”，不能被“在绳上禁跳”
        # 保护拦住。若之前一次爬绳判顶漏判（姿态没刷新），dl_climb_latched
        # 会卡死 True → dl_on_rope 恒 True → _dl_jump 把每一跳都吞掉，
        # 表现为“下跳 4 次仍未下去”，但手动按能下去。每帧进入 DROP_DOWN
        # 都清一次，保证跳键一定能发出去。
        state["dl_climb_latched"] = False
        state["dl_on_rope"] = False
        if _dl_interrupt_for_fight(
                state, snap, mm, now,
                max_below_px=float(CONFIG.get("dual_layer_interrupt_layer_px", 50.0))):
            return
        count = int(state.get("dl_prepare_jumps") or 0)
        max_jumps = max(1, int(CONFIG.get("dual_layer_drop_max_jumps", 4)))
        shift_until = state.get("dl_drop_shift_until")
        if shift_until is not None:
            # 连跳没下去：先横向挪一小段换个落点，再回 IDLE 重新判断
            if now < float(shift_until):
                _dl_dir_down(state, state.get("dl_drop_shift_dir") or "left")
                _dl_dir_up(state, "up")
                _dl_dir_up(state, "down")
                _dl_dir_up(state, "right" if state.get("dl_drop_shift_dir") == "left"
                           else "left")
                return
            _dl_release_dirs(state)
            state["dl_drop_shift_until"] = None
            state["dl_drop_shift_dir"] = None
            state["dl_prepare_down_at"] = None
            state["dl_prepare_jumps"] = 0
            state["dl_no_monster_since"] = None
            state["dl_idle_wait_eff"] = None
            state["dl_phase"] = "IDLE"
            state["dl_phase_enter_at"] = now
            return

        if count >= max_jumps:
            # 连跳上限：记录失败点，回 IDLE 后不要立刻又选同一个点。
            _used_dp = state.get("dl_drop_used")
            if _used_dp is not None:
                _dp_key = (round(float(_used_dp[0]), 1), round(float(_used_dp[1]), 1))
                _dp_block = _rand_s(CONFIG.get("multi_layer_drop_block_s", (8.0, 15.0)), 10.0)
                state.setdefault("dl_drop_blocked", {})[_dp_key] = now + _dp_block
                log(f"[双层挂机] 下跳点 ({_dp_key[0]:.1f},{_dp_key[1]:.1f}) "
                    f"连续失败，拉黑 {_dp_block:.0f}s")
            # 不再原地无限跳，横向挪一段换落点（时长按“能真正走开”标定）
            d = random.choice(("left", "right"))
            shift_s = (_rand_s(CONFIG.get("dual_layer_drop_shift_s", (0.9, 1.5)))
                       if CONFIG.get("human_enabled", False) else 1.2)
            state["dl_drop_shift_dir"] = d
            state["dl_drop_shift_until"] = now + shift_s
            log(f"[双层挂机] 下跳 {count} 次仍未下去，向{d}挪 {shift_s:.1f}s 换落点")
            _dl_release_dirs(state)
            return

        _dl_dir_down(state, "down")
        _dl_dir_up(state, "up")
        _dl_dir_up(state, "left")
        _dl_dir_up(state, "right")

        if state.get("dl_prepare_down_at") is None:
            state["dl_prepare_down_at"] = now   # 记录开始按住 down 的时刻
        if not CONFIG.get("human_enabled", False):
            _hold_need = 0.15
        elif CONFIG.get("human_lognorm_enabled", True):
            _hold_need = _rand_lognorm_s(0.15, 0.25, 0.12, 0.20)
        else:
            _hold_need = 0.15 * random.uniform(0.85, 1.15)
        down_ready = (now - float(state["dl_prepare_down_at"])) >= _hold_need

        if down_ready and now >= state.get("dl_jump_cooldown_until", 0):
            _dl_jump(state)
            pause = (_rand_s(CONFIG.get("dual_layer_drop_pause_s", (0.45, 0.65)))
                     if CONFIG.get("human_enabled", False) else 0.5)
            cool = max(_rand_s(CONFIG["dual_layer_jump_cooldown_s"]), pause)
            state["dl_jump_cooldown_until"] = now + cool
            state["dl_prepare_jumps"] = count + 1

        first_y = state.get("dl_prepare_first_y")
        dropped = (first_y is not None
                   and me_cy - float(first_y) >= 8.0)
        # 只有“进入时不是 lower、现在判成 lower”才算层判定成功；避免层判定
        # 抖动（upper→lower 一秒内来回）时 0 帧就宣布下跳成功，随后又原地
        # 触发下一次下跳。并且至少真的跳过一次才允许判定。
        _from_layer = state.get("dl_drop_from_layer")
        _layer_ok = (layer == "lower" and _from_layer != "lower")
        _jumped = int(state.get("dl_prepare_jumps") or 0) >= 1
        if ((_layer_ok or dropped) and _jumped):
            log(f"[双层挂机] 已下到下层（me_cy={me_cy:.1f}，"
                f"层判定={layer or '未知'}，起始层={_from_layer or '未知'}），"
                "对齐等待稳定")
            _dl_release_dirs(state)
            state["dl_y_stable_count"] = 0
            state["dl_last_rm_y"] = None
            state["dl_jump_cooldown_until"] = 0.0
            state["dl_stuck_first_y"] = None
            state["dl_stuck_first_at"] = None
            state["dl_prepare_down_at"] = None
            state["dl_prepare_jumps"] = 0
            state["dl_drop_shift_until"] = None
            state["dl_drop_shift_dir"] = None
            state["dl_drop_from_layer"] = None
            state["dl_drop_nowhere_n"] = 0   # 本次下跳已成功，离绳重试计数归零
            state["dl_transition_dir"] = "down"   # 本次是上层→下层
            state.pop("dl_align_samples", None)    # 新一次切层，别复用上一轮稳定样本
            state["dl_phase"] = "ALIGN"
            state["dl_phase_enter_at"] = now
        return

    # ============================================================
    # MOVE_TO_TP: 走到瞬移点 X（下层平台水平移动）
    # ============================================================
    if phase == "MOVE_TO_TP":
        _gap = float(CONFIG.get("dual_layer_interrupt_layer_px", 50.0))
        if _dl_interrupt_for_fight(
                state, snap, mm, now,
                max_above_px=(_gap if layer == "lower" else None),
                max_below_px=(_gap if layer == "upper" else None)):
            return
        tp = state.get("dl_tp_target") or {}
        try:
            tx = float(tp.get("x"))
            ty_raw = tp.get("y")
            ty = float(ty_raw) if ty_raw is not None else me_cy
        except (TypeError, ValueError):
            _dl_release_dirs(state)
            state["dl_phase"] = "IDLE"
            return
        tp_arrive = float(CONFIG.get("dual_layer_tp_arrive_px", 6.0))
        try:
            aim_x = float(tp.get("aim_x"))
        except (TypeError, ValueError):
            aim_x = tx
        dx = aim_x - me_cx
        if abs(dx) <= tp_arrive:
            # 到达点先做 Y 校验：轻微偏差只告警，差得离谱（点画错）才拉黑
            y_diff = abs(me_cy - ty)
            y_warn = float(CONFIG.get("dual_layer_tp_y_warn_px", 15.0))
            y_block = float(CONFIG.get("dual_layer_tp_y_block_px", 30.0))
            if y_diff > y_block:
                key = (round(tx, 1), round(ty, 1))
                block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
                state.setdefault("dl_tp_blocked", {})[key] = now + block_s
                log(f"[双层挂机] 瞬移点 Y 与角色差 {y_diff:.1f}px"
                    f"（>{y_block:.0f}），疑似点画错，拉黑 {block_s:.0f}s")
                _dl_release_dirs(state)
                state["dl_tp_target"] = None
                state["dl_tp_settle_until"] = None
                state["dl_no_monster_since"] = None
                state["dl_phase"] = "IDLE"
                return
            if y_diff > y_warn:
                log(f"[双层挂机] 瞬移点 Y 偏差 {y_diff:.1f}px，仍按一次试试")
            _dl_release_dirs(state)
            settle = state.get("dl_tp_settle_until")
            if settle is None:
                # 到位先"瞄一下"再按键，不秒按
                state["dl_tp_settle_until"] = now + (
                    _rand_ms(CONFIG.get("dual_layer_tp_settle_ms", (120, 250)))
                    if CONFIG.get("human_enabled", False) else 0.05)
                return
            if now < float(settle):
                return
            state["dl_tp_settle_until"] = None
            state["dl_tp_target"] = dict(tp, at=now, pressed=False)
            state["dl_phase"] = "TP_UP"
            state["dl_phase_enter_at"] = now
            return
        # 接近点改短点按，避免小地图低频导致过冲左右抖
        # 阈值拉宽到 nudge_zone_px（默认 20px），让连续按住更早介入；
        # 间隔走右偏对数正态（150~500ms）并加跳过概率，避免节拍器碎步。
        state["dl_tp_settle_until"] = None
        _tp_nudge_zone = float(CONFIG.get("dual_layer_tp_nudge_zone_px", 20.0))
        if abs(dx) <= _tp_nudge_zone:
            # 点按也可能被地形挡住：同样要接卡住检测，否则会一直循环到 25s 超时
            if _dl_move_stuck(state, "MOVE_TO_TP", me_cx, now):
                key_tp = (round(tx, 1), round(ty, 1))
                block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
                state.setdefault("dl_tp_blocked", {})[key_tp] = now + block_s
                log(f"[双层挂机] 接近瞬移点 1.2s 没位移（可能被挡），"
                    f"拉黑 {block_s:.0f}s 后换入口")
                _dl_release_dirs(state)
                state["dl_tp_target"] = None
                state["dl_tp_settle_until"] = None
                state["dl_tp_nudge_until"] = None
                state["dl_no_monster_since"] = None
                state["dl_phase"] = "IDLE"
                state["dl_phase_enter_at"] = now
                return
            _dl_release_dirs(state)
            if now < float(state.get("dl_tp_nudge_until") or 0.0):
                return
            key = "right" if dx > 0 else "left"
            if CONFIG.get("human_enabled"):
                # 20% 概率「懒得动」跳过这一拍：只刷新间隔，不按键
                _skip_p = float(CONFIG.get("dual_layer_tp_nudge_skip_prob", 0.20))
                if random.random() < _skip_p:
                    state["dl_tp_nudge_until"] = now + _rand_ms(
                        CONFIG.get("dual_layer_tp_nudge_interval_ms",
                                   (150, 500)))
                    return
                # 接近瞬移点的左右微调也走统一转身过渡：朝向相反时先收脚再点
                _human_turn_transition(state, key, old_key="",
                                       release=lambda: None)
                # 按住时长右偏对数正态：50~120ms（均值 85ms，中位数 ≈72ms）
                try:
                    _nudge_ms = max(
                        float(CONFIG.get("human_min_press_ms", 60) or 0),
                        _rand_ms(CONFIG.get(
                            "dual_layer_tp_nudge_hold_ms", (50, 120))) * 1000.0)
                    kb.down(key)
                    try:
                        sleep(_nudge_ms / 1000.0)
                    finally:
                        kb.up(key)
                except Exception:
                    try:
                        kb.up(key)
                    except Exception:
                        pass
                # 间隔右偏对数正态：150~500ms（均值 325ms，中位数 ≈280ms）
                state["dl_tp_nudge_until"] = now + _rand_ms(
                    CONFIG.get("dual_layer_tp_nudge_interval_ms", (150, 500)))
            else:
                # 非拟人化：保持旧固定节奏（间隔 120ms，按住 60ms），但阈值已放宽
                try:
                    kb.down(key)
                    sleep(0.06)
                    kb.up(key)
                except Exception:
                    try:
                        kb.up(key)
                    except Exception:
                        pass
                state["dl_tp_nudge_until"] = now + 0.12
            return
        _dl_dir_down(state, "right" if dx > 0 else "left")
        _dl_dir_up(state, "left" if dx > 0 else "right")
        _dl_dir_up(state, "up")
        _dl_dir_up(state, "down")
        if _dl_move_stuck(state, "MOVE_TO_TP", me_cx, now):
            # 被地形挡住：拉黑该瞬移点，回 IDLE 换下一个入口
            key_tp = (round(tx, 1), round(ty, 1))
            block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
            state.setdefault("dl_tp_blocked", {})[key_tp] = now + block_s
            log(f"[双层挂机] 走向瞬移点 1.2s 没位移（可能被挡），"
                f"拉黑 {block_s:.0f}s 后换入口")
            _dl_release_dirs(state)
            state["dl_tp_target"] = None
            state["dl_tp_settle_until"] = None
            state["dl_tp_nudge_until"] = None
            state["dl_no_monster_since"] = None
            state["dl_phase"] = "IDLE"
            state["dl_phase_enter_at"] = now
            return
        return

    # ============================================================
    # TP_UP: 在瞬移点按 上+瞬移键，等层判定变成 upper
    # ============================================================
    if phase == "TP_UP":
        tp = state.get("dl_tp_target") or {}
        seq = getattr(mm, "seq", None)
        if not tp.get("pressed"):
            if now < float(tp.get("retry_at") or 0.0):
                return
            _dl_release_dirs(state)
            _dl_teleport_up(state)
            state["dl_tp_target"] = dict(
                tp, pressed=True, press_y=me_cy, press_seq=seq,
                at=time.monotonic())
            return
        at = float(tp.get("at") or now)
        wait_s = float(CONFIG.get("dual_layer_tp_wait_s", 0.6))
        if CONFIG.get("human_enabled", False):
            wait_s *= random.uniform(0.9, 1.1)
        press_y = tp.get("press_y")
        press_y = float(press_y) if press_y is not None else me_cy
        press_seq = tp.get("press_seq")
        new_frame = (seq is not None and press_seq is not None
                     and seq != press_seq)
        y_gain = press_y - me_cy          # 正数 = 比按下时往上走了
        # 成功判据：出现新小地图帧，且（判层变上层 或 相对按下时上升 ≥4px）。
        # 不再用“绝对 Y ≤ 点Y-4”，避免点画偏时假成功→走回来→再按的死循环。
        _tp_done = (layer == "upper" or y_gain >= 4.0)
        if mode == "multi_layer" and ml_levels and ml_level is not None:
            # 多层：必须离开当前层（层号变小）才算瞬移成功，
            # 不能再用二元 layer=="upper"（中层也会被判成 upper）
            _tp_lv = _ml_level_of(me_cy, ml_levels)
            _tp_done = bool(_tp_lv is not None
                            and int(_tp_lv) < int(ml_level)
                            and str(state.get("ml_dir") or "") == "up")
        if (new_frame or seq is None) and _tp_done:
            log(f"[双层挂机] 瞬移成功，已到上层（上升 {y_gain:.1f}px，"
                f"层判定={layer or '未知'}）")
            _dl_release_dirs(state)
            state["dl_tp_target"] = None
            state["dl_active_rope"] = None
            state["dl_drop_no_rope"] = False
            state["dl_tp_settle_until"] = None
            state["dl_tp_nudge_until"] = None
            state["dl_transition_dir"] = "up"     # 本次是下层→上层（瞬移）
            state.pop("dl_align_samples", None)    # 新一次切层，别复用上一轮稳定样本
            state["dl_phase"] = "ALIGN"
            state["dl_phase_enter_at"] = now
            return
        if now - at < wait_s:
            return
        tries = int(tp.get("tries") or 0) + 1
        max_tries = max(1, int(CONFIG.get("dual_layer_tp_tries", 2)))
        if tries < max_tries:
            log(f"[双层挂机] 瞬移点没生效，稍等再试（{tries}/{max_tries}）")
            if CONFIG.get("human_enabled", False):
                if random.random() < float(CONFIG.get(
                        "dual_layer_tp_retry_long_prob", 0.2)):
                    retry_pause = _rand_s((0.8, 1.2))
                else:
                    retry_pause = _rand_s((0.2, 0.6))
            else:
                retry_pause = 0.2
            state["dl_tp_target"] = dict(
                tp, tries=tries, pressed=False,
                retry_at=time.monotonic() + retry_pause)
            return
        # 失败：先退 5~15px 再拉黑（拟人化：不原地机械连按）
        if CONFIG.get("human_enabled", False):
            try:
                _back = "right" if me_cx >= float(tp.get("x") or 0) else "left"
                _back_s = random.uniform(
                    *CONFIG.get("dual_layer_tp_retreat_px", (5.0, 15.0)))
                _spd = _clamp(float(state.get("speed_est")
                                    or CONFIG["speed_px_per_sec"]), 5.0, 120.0)
                _dl_dir_down(state, _back)
                _dl_dir_up(state, "left" if _back == "right" else "right")
                sleep(min(0.6, _back_s / _spd))
            except Exception:
                pass
            finally:
                _dl_release_dirs(state)
        # 失败：拉黑该点，回 IDLE 重新选最近的入口
        block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
        key = (round(float(tp.get("x") or 0), 1),
               round(float(tp.get("y") or 0), 1))
        state.setdefault("dl_tp_blocked", {})[key] = now + block_s
        log(f"[双层挂机] 瞬移点 ({key[0]},{key[1]}) 连续 {max_tries} 次无效，"
            f"拉黑 {block_s:.0f}s 后换下一个")
        _dl_release_dirs(state)
        state["dl_tp_target"] = None
        state["dl_tp_settle_until"] = None
        state["dl_tp_nudge_until"] = None
        state["dl_no_monster_since"] = None
        state["dl_phase"] = "IDLE"
        return

    # ============================================================
    # APPROACH: 走向绳子 X 位置（竖绳：只需要走到绳子水平位置，不管 Y）
    # ============================================================
    if phase == "APPROACH":
        _gap = float(CONFIG.get("dual_layer_interrupt_layer_px", 50.0))
        if _dl_interrupt_for_fight(
                state, snap, mm, now,
                max_above_px=(_gap if layer == "lower" else None),
                max_below_px=(_gap if layer == "upper" else None)):
            return
        if rope_x is None:
            _dl_release_dirs(state)
            state["dl_phase"] = "IDLE"
            return
        dx_to_rope = rope_x - me_cx  # 走到绳子水平位置

        if abs(dx_to_rope) <= arrive_px:
            # 到达绳子 X 位置 → 往上爬（上层→下层已改为原地 下+跳）
            _dl_release_dirs(state)
            state["dl_phase_enter_at"] = now
            state["dl_stuck_first_y"] = None
            state["dl_stuck_first_at"] = None
            state["dl_y_stable_count"] = 0
            state["dl_last_rm_y"] = None
            state["dl_jump_cooldown_until"] = 0.0
            state["dl_x_align_count"] = 0
            state["dl_x_align_seq"] = None
            state["dl_grab_fail_since"] = None
            state["dl_grab_start_y"] = None
            state["dl_grab_dir"] = None
            # 防假抓绳：以进入抓绳阶段的 Y 为基准，必须真的跳起并上升
            # grab_rise_px 才允许锁绳。否则站在绳底（Y 恰好落在绳段内）
            # 会被直接判“已抓住”，只按 up 不跳，永远爬不上去。
            state["dl_jump_from_y"] = me_cy
            state["dl_climb_latched"] = False
            state["dl_climb_off_since"] = None
            state["dl_climb_confirm"] = 0
            state["dl_climb_last_seq"] = None
            state["dl_grab_rose_confirm"] = 0
            state["dl_grab_rose_last_seq"] = None
            state["dl_grab_cycle"] = 0
            state["dl_grab_backoff_count"] = 0
            state["dl_grab_backoff_until"] = 0.0
            state["dl_switch_from_y"] = me_cy
            state["dl_outside_sweet_since"] = None    # 甜点外计时：进入时还没走，不计时
            state["dl_sweet_zone"] = None             # 甜区滞回状态：进入时重新归区
            state["dl_sweet_hold_since"] = None       # 松手静置计时：进入时清零
            state["dl_force_brake_at"] = None         # 超时刹车计时：进入时清零
            state["dl_last_jump_at"] = 0.0            # 起跳计时重置，避免继承上一轮超时
            state["dl_climb_saw_mid"] = False         # 本次爬绳是否见过"中间"（爬绳姿态）
            state["dl_dismount_done"] = False         # 新一轮爬绳，允许到顶后补一次下绳
            state["dl_mid_off_since"] = None          # 中间姿态消失计时（到顶判定）
            log("[双层挂机] 到达绳子 X，往上爬（JUMP_SWITCH_DOWN）")
            state["dl_phase"] = "JUMP_SWITCH_DOWN"  # 往上爬
            return

        # 水平方向
        if abs(dx_to_rope) > 1.5:
            _dl_dir_down(state, "right" if dx_to_rope > 0 else "left")
            _dl_dir_up(state, "left" if dx_to_rope > 0 else "right")
            if _dl_move_stuck(state, "APPROACH", me_cx, now,
                              window_s=2.5, min_px=0.4):
                # 被地形挡住：拉黑这根绳子一段时间，回 IDLE 换别的入口
                if rope_x is not None and top_y is not None and bot_y is not None:
                    rkey = (round(float(rope_x), 1), round(float(top_y), 1),
                            round(float(bot_y), 1))
                    block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
                    state.setdefault("dl_rope_blocked", {})[rkey] = now + block_s
                log("[双层挂机] 走向绳子 1.2s 没位移（可能被挡），"
                    "回 IDLE 换入口")
                _dl_release_dirs(state)
                state["dl_active_rope"] = None
                state["dl_no_monster_since"] = None
                state["dl_phase"] = "IDLE"
                state["dl_phase_enter_at"] = now
                return
        else:
            _dl_dir_up(state, "left")
            _dl_dir_up(state, "right")
        # 走向绳子 X 的过程中不带上/下键：避免还没对齐就提前下平台或爬绳
        _dl_dir_up(state, "up")
        _dl_dir_up(state, "down")
        return

    # ============================================================
    # JUMP_SWITCH_DOWN: 在绳子下方 → 跳起抓绳，然后按住 up 爬上去
    #   跳只用于"还没上绳"的那一下；爬上绳子后绝不再按跳
    #   （在绳子上按跳会松手掉回下层，反复几次就变成原地跳）
    # ============================================================
    if phase == "JUMP_SWITCH_DOWN":
        if rope_x is None or top_y is None:
            _dl_release_dirs(state)
            state["dl_phase"] = "IDLE"
            return
        # 后续挂绳/死锁判断都要用水平误差，必须在所有分支引用前完成赋值。
        x_error = me_cx - rope_x

        # 挂绳恢复必须在本帧完成目标切换并继续执行爬绳，不能回 IDLE：
        # IDLE 会把靠近下跳点的位置视为平台而跳过挂绳分支，下一帧又重新选
        # 原来的目标绳，形成"选 B → 发现挂在 A → IDLE → 再选 B"死循环。
        if not state.get("dl_climb_latched") and _physical_rope_info is not None:
            _physical_m = _physical_rope_info[0]
            if (_physical_rope_info[1] == "climbing"
                    and abs(me_cx - float(_physical_m["x"])) <= _climb_x_tol
                    and abs(float(_physical_m["x"]) - float(rope_x)) > 0.5):
                log(f"[双层挂机] 目标绳 X={float(rope_x):.1f} 与实际挂绳 "
                    f"X={float(_physical_m['x']):.1f} 不一致，本帧改爬当前绳到顶下绳")
                _dl_release_dirs(state)
                rope_x = float(_physical_m["x"])
                top_y = float(_physical_m["top"])
                bot_y = float(_physical_m["bot"])
                mid_y = (top_y + bot_y) / 2.0
                rope_region = "climbing"
                _rope_info = _physical_rope_info
                x_error = me_cx - rope_x
                state["dl_active_rope"] = {
                    "x": rope_x, "top": top_y, "bot": bot_y}
                state["dl_climb_latched"] = False
                state["dl_climb_saw_mid"] = False
                state["dl_mid_off_since"] = None
                state["dl_climb_confirm"] = 0
                state["dl_climb_last_seq"] = None
                state["dl_grab_rose_confirm"] = 0
                state["dl_grab_rose_last_seq"] = None
                state["dl_grab_fail_since"] = None
                state["dl_grab_start_y"] = me_cy
                state["dl_grab_cycle"] = 0
                state["dl_jump_from_y"] = None
                state["dl_far_stall_since"] = None
                state["dl_rope_above_key"] = None
                state["dl_rope_above_since"] = None
                state["dl_dismount_done"] = False
                state["dl_no_monster_since"] = None
                state["dl_rm_missing_since"] = None
                state["dl_rope_stall_recover_n"] = 0
                state["dl_rope_still_since"] = None
                state["dl_rope_still_y"] = None
                state["dl_phase_enter_at"] = now
                # 不 return：继续使用下面已有的锁绳、按 up、到顶与 ALIGN 逻辑。

        # 方案B：人在绳顶之上且尚未锁定爬绳 → 这根绳从下方永远抓不到，
        # 禁止原地起跳。否则 4s 抓绳失败 → IDLE → 2s 无怪又选回同一根，
        # 表现为"卡在绳子上面一直跳"，层号也永远不变。
        # 已锁绳（爬到顶附近）或距绳顶 ≤1px 的检测抖动不在拦截范围。
        _above_top = (rope_region == "above"
                      and not state.get("dl_climb_latched")
                      and me_cy < float(top_y) - 1.0)
        if _above_top:
            _above_key = (round(float(rope_x), 1), round(float(top_y), 1))
            if state.get("dl_rope_above_key") != _above_key:
                state["dl_rope_above_key"] = _above_key
                state["dl_rope_above_since"] = now
            elif now - float(state["dl_rope_above_since"]) >= 0.35:
                _rkey_b = ((round(float(rope_x), 1), round(float(top_y), 1),
                            round(float(bot_y), 1)) if bot_y is not None else None)
                if _rkey_b is not None:
                    state.setdefault("dl_rope_blocked", {})[_rkey_b] = (
                        now + _rand_s(CONFIG.get("dual_layer_rope_above_block_s", 20.0), 20.0))
                log(f"[双层挂机] 人在绳顶之上（me_cy={me_cy:.1f} < 绳顶={float(top_y):.1f}），"
                    "无法从下方抓取，拉黑该绳并回 IDLE 换入口")
                _dl_release_dirs(state)
                state["dl_rope_above_key"] = None
                state["dl_rope_above_since"] = None
                state["dl_climb_latched"] = False
                state["dl_climb_saw_mid"] = False
                state["dl_climb_confirm"] = 0
                state["dl_climb_last_seq"] = None
                state["dl_grab_rose_confirm"] = 0
                state["dl_grab_rose_last_seq"] = None
                state["dl_grab_fail_since"] = None
                state["dl_grab_start_y"] = None
                state["dl_grab_cycle"] = 0
                state["dl_jump_from_y"] = None
                state["dl_active_rope"] = None
                state["dl_switch_from_y"] = None
                state["dl_no_monster_since"] = None
                state["dl_phase"] = "IDLE"
                state["dl_phase_enter_at"] = now
                return
        else:
            state["dl_rope_above_key"] = None
            state["dl_rope_above_since"] = None

        # 远距离死锁脱离：误差超出方向跳带后，现有门控不会起跳；若此时挂在
        # 别的绳上或被地形挡住，方向键也不会产生位移。持续 2s X/Y 完全不动
        # 就主动带方向跳一次，脱离当前状态后回 IDLE 重选，避免永久静止。
        _far_stall = (not state.get("dl_climb_latched")
                      and abs(x_error) > max(6.0, 2.0 * _climb_x_tol))
        if _far_stall:
            _stall_at = state.get("dl_far_stall_since")
            _stall_x = state.get("dl_far_stall_x")
            _stall_y = state.get("dl_far_stall_y")
            _moved = (_stall_x is not None and _stall_y is not None
                      and (abs(me_cx - float(_stall_x)) > 0.4
                           or abs(me_cy - float(_stall_y)) > 0.4))
            if _stall_at is None or _moved:
                state["dl_far_stall_since"] = now
                state["dl_far_stall_x"] = me_cx
                state["dl_far_stall_y"] = me_cy
            elif now - float(_stall_at) >= 2.0:
                _escape_dir = "right" if x_error < 0 else "left"
                log(f"[双层挂机] 抓绳水平误差 {x_error:+.1f}px 且 2s 无位移，"
                    f"按 {_escape_dir}+跳跃 脱离后重选入口")
                _dl_release_dirs(state)
                state["dl_on_rope"] = False
                _dl_dir_down(state, _escape_dir)
                _dl_jump(state, grab=True)
                _dl_dir_up(state, _escape_dir)
                _dl_release_dirs(state)
                state["dl_jump_cooldown_until"] = now + 0.8
                state["dl_phase"] = "IDLE"
                state["dl_active_rope"] = None
                state["dl_no_monster_since"] = None
                state["dl_rm_missing_since"] = None
                state["dl_grab_fail_since"] = None
                state["dl_grab_start_y"] = None
                state["dl_switch_from_y"] = None
                state["dl_far_stall_since"] = None
                return
        else:
            state["dl_far_stall_since"] = None

        # 抓绳把「是否已上绳」与「是否起跳」解耦，避免绕绳转圈：
        #   on_rope（维护用）：几何 Y 落在绳段内即视为已抓绳，只按 up 爬，
        #                      绝不按跳、绝不左右动，X 微小抖动不影响。
        #   起跳：没上绳就朝绳修正 X + 按住 up，冷却到了就跳（不卡 X 精度，
        #         否则小地图抖动会让起跳几乎永不发生）。
        # 几何在绳段内还不够，X 也要贴近（否则绳旁按 up 不动会被当成已抓绳）
        # SKILL 绳锚定：已落在绳段内且 X 误差 <= 锚定带时，把“判定用误差”当作 0。
        # 黄菱形与绳子存在 1~2px 系统偏差 + 视觉抖动，严格比 2px 会反复闪断，
        # 导致 confirm/rose_n 计数被打断、永远锁不上绳（实测的“原地跳”）。
        _anchor_ok = (rope_region == "climbing"
                      and abs(x_error) <= _climb_x_tol)
        climbing_now = _anchor_ok
        seq = getattr(mm, "seq", None)

        # 爬绳粘性锁（滞回）+ 防误触：
        #   1) 单帧检测抖动（me_cy 偶发落到绳段内）不能锁死——必须连续
        #      confirm_frames 个新小地图帧都判定 climbing 才锁定，避免角色
        #      明明在下层平台（me_cy=46.5）却因一帧抖到 43.5 被锁 25s 死循环。
        #   2) 锁定后只按 up、绝不跳、不动左右；仅两种情况解锁恢复起跳抓绳：
        #        a. 爬到顶进入 ALIGN（退出 phase，下面复位）；
        #        b. 确认真掉回下层：rope_region=="below" 持续超过宽限时间。
        #      注意 above（接近顶端、me_cy<top_y）不算脱离——那是快到顶了，
        #      让它正常爬到 ALIGN；脱离判定用 rope_region 而非 me_cy>bot_y+margin，
        #      避免下层平台 me_cy 恰好卡在边界（46.5 vs bot_y+3=46.5）永不解锁。
        confirm_frames = max(1, int(CONFIG.get("dual_layer_climb_confirm_frames", 1)))
        dismount_grace = float(CONFIG.get("dual_layer_dismount_grace_s", 1.0))
        grab_settle = float(CONFIG.get("dual_layer_grab_settle_s", 0.6))
        # 抓绳失败退避参数：连续 N 次"抓住又掉"后横移退避，退避 M 次仍失败则拉黑绳子换入口
        backoff_after = max(1, int(CONFIG.get("dual_layer_grab_backoff_after", 3)))
        max_backoffs = max(0, int(CONFIG.get("dual_layer_grab_max_backoffs", 2)))
        backoff_s = float(CONFIG.get("dual_layer_grab_backoff_s", 1.2))

        if climbing_now and seq is not None and seq != state.get("dl_climb_last_seq"):
            state["dl_climb_confirm"] = int(state.get("dl_climb_confirm") or 0) + 1
            state["dl_climb_last_seq"] = seq
        elif not climbing_now:
            state["dl_climb_confirm"] = 0
            state["dl_climb_last_seq"] = None

        # 排除"跳跃抛物线假抓绳"：
        #   起跳后黄菱形会一路升到抛物线顶点（小地图上约升 6-7px），途中必然穿过
        #   绳子 Y 区间。若单帧满足"Y 上升 ≥1px"就判抓到，会停止起跳、只按 up，
        #   结果只是普通跳落回平台，dismount_grace 后再判"脱离"又跳——原地跳死循环。
        #   因此要求：①距上次起跳已过 grab_settle；②Y 比起跳点确实上升 ≥6px
        #   （超过普通跳跃弧度）；③连续 grab_rose_frames 个新小地图帧都保持在该
        #   阈值之上且判定 climbing，不回落，才锁定。
        last_jump_at = float(state.get("dl_last_jump_at") or 0.0)
        jump_from_y = state.get("dl_jump_from_y")
        grab_settled = (last_jump_at <= 0.0) or (now - last_jump_at >= grab_settle)
        _rise_mag = int(CONFIG.get("dual_layer_minimap_mag", 4))
        grab_rise_px = (float(CONFIG.get("dual_layer_grab_world_rise_px", 40))
                        / float(2 ** _rise_mag))
        grab_rise_px = max(1.5, grab_rise_px)
        grab_rose_need = max(1, int(CONFIG.get("dual_layer_grab_rose_frames", 2)))
        # 外层模型姿态：配置里“中间”= 爬绳动作。TTL 内报过中间且持续 0.2s，
        # 只要小地图在绳段附近（不要求精确 2px、不要求上升量）就直接锁绳。
        _outer_ttl = float(CONFIG.get("realme_facing_ttl_s", 1.5))
        _outer_rope = (
            state.get("realme_facing_model") == "middle"
            and now - float(state.get("realme_facing_model_at") or 0.0) <= _outer_ttl)
        if _outer_rope:
            if state.get("dl_outer_mid_since") is None:
                state["dl_outer_mid_since"] = now
            # 本次抓绳开始后（已起跳或已锁绳）只要报过"中间"就记下。
            # 小地图上升锁绳的路径常常在锁绳前就报过中间，若只认锁绳之后，
            # 到顶判定永远起不来，表现为"realme 已切走但脚本还在等 Y"。
            if (state.get("dl_climb_latched")
                    or str(state.get("dl_phase") or "") == "JUMP_SWITCH_DOWN"):
                state["dl_climb_saw_mid"] = True
        else:
            state["dl_outer_mid_since"] = None
        _outer_ready = (
            _outer_rope
            and now - float(state.get("dl_outer_mid_since") or now) >= 0.2
            and rope_region in ("climbing", "above")
            and abs(x_error) <= arrive_px)
        # 没有起跳基准（没真正跳过）不算上升，避免绳底几何误判为已抓绳
        grab_rose = (jump_from_y is not None
                     and me_cy <= float(jump_from_y) - grab_rise_px)
        # 连续帧计数：只在新小地图帧（seq 变化）上累计，且必须 climbing + 升够
        if climbing_now and grab_rose and seq is not None and seq != state.get("dl_grab_rose_last_seq"):
            state["dl_grab_rose_confirm"] = int(state.get("dl_grab_rose_confirm") or 0) + 1
            state["dl_grab_rose_last_seq"] = seq
        elif not (climbing_now and grab_rose):
            state["dl_grab_rose_confirm"] = 0
            state["dl_grab_rose_last_seq"] = None

        # 抓绳诊断：未锁绳时每 0.5s 打一行，直接看出卡在哪个条件。
        # 排查完可以从这里删掉，不影响任何判定。
        if (not state.get("dl_climb_latched")
                and seq is not None
                and seq != state.get("dl_grab_diag_seq")
                and now - float(state.get("dl_grab_diag_at") or 0.0) >= 0.5):
            state["dl_grab_diag_seq"] = seq
            state["dl_grab_diag_at"] = now
            _from_txt = ("%.1f" % float(jump_from_y)
                         if jump_from_y is not None else "无")
            _rise_txt = ("%.1f" % (float(jump_from_y) - me_cy)
                         if jump_from_y is not None else "-")
            log(f"[双层挂机] 抓绳诊断：region={rope_region} "
                f"err={x_error:+.1f} x_ok={int(bool(_climb_x_ok))} "
                f"anchor={int(bool(_anchor_ok))} "
                f"me_cy={me_cy:.1f} from_y={_from_txt} rise={_rise_txt} "
                f"rose={int(bool(grab_rose))} "
                f"confirm={int(state.get('dl_climb_confirm') or 0)}/"
                f"{confirm_frames} rose_n={int(state.get('dl_grab_rose_confirm') or 0)}/"
                f"{grab_rose_need}")

        _lock_by_map = (
            int(state.get("dl_climb_confirm") or 0) >= confirm_frames
            and grab_settled
            and int(state.get("dl_grab_rose_confirm") or 0) >= grab_rose_need)
        if (not state.get("dl_climb_latched")
                and (_lock_by_map or _outer_ready)):
            log(f"[双层挂机] 已抓住绳子（"
                f"{'外层姿态=中间' if _outer_ready else '小地图上升'}），"
                f"锁定只按 up 不跳（me_cy={me_cy:.1f}）")
            state["dl_climb_latched"] = True
            state["dl_climb_seen_x"] = me_cx      # 爬绳 X 基准：用于识别"被撞下绳"
            state["dl_climb_off_since"] = None
            state["dl_last_jump_at"] = 0.0
            state["dl_jump_from_y"] = None
            state["dl_grab_dir"] = None
            state["dl_grab_rose_confirm"] = 0
            state["dl_grab_rose_last_seq"] = None
            state["dl_grab_cycle"] = 0
            # 刚锁绳时重置爬绳停滞计时：否则会把“还没抓住时在绳底等待”的时间
            # 算进来，出现“明明刚抓住，2s 后就被判停滞并改向下跳”。
            state["dl_rope_still_since"] = now
            state["dl_rope_still_y"] = me_cy
        elif state.get("dl_climb_latched"):
            if _outer_rope:
                # 外层模型仍报“中间”（爬绳姿态）：小地图 Y 抖动不算脱离
                state["dl_climb_off_since"] = None
            elif rope_region == "below":    # 掉回下层平台才累计脱离
                if state.get("dl_climb_off_since") is None:
                    state["dl_climb_off_since"] = now
                elif now - state["dl_climb_off_since"] >= dismount_grace:
                    log(f"[双层挂机] 确认已脱离绳子，恢复起跳抓绳（me_cy={me_cy:.1f}）")
                    state["dl_climb_latched"] = False
                    state["dl_climb_off_since"] = None
                    state["dl_climb_confirm"] = 0
                    state["dl_climb_last_seq"] = None
                    state["dl_grab_rose_confirm"] = 0
                    state["dl_grab_rose_last_seq"] = None
                    # 计数一次"抓住又掉"的失败循环；达到阈值先横移退避，退避次数
                    # 用尽仍失败则拉黑当前绳子回 IDLE 换入口（瞬移点/另一根绳），
                    # 不再原地空转到 25s 超时。
                    state["dl_grab_cycle"] = int(state.get("dl_grab_cycle") or 0) + 1
                    if int(state["dl_grab_cycle"]) >= backoff_after:
                        bc = int(state.get("dl_grab_backoff_count") or 0) + 1
                        state["dl_grab_backoff_count"] = bc
                        state["dl_grab_cycle"] = 0
                        if bc > max_backoffs:
                            if (rope_x is not None and top_y is not None
                                    and bot_y is not None):
                                rkey = (round(float(rope_x), 1),
                                        round(float(top_y), 1),
                                        round(float(bot_y), 1))
                                block_s = _rand_s(
                                    CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
                                state.setdefault("dl_rope_blocked", {})[rkey] = (
                                    now + block_s)
                            log("[双层挂机] 抓绳多次失败（退避仍无效），"
                                "拉黑当前绳子回 IDLE 换入口")
                            _dl_release_dirs(state)
                            state["dl_phase"] = "IDLE"
                            state["dl_active_rope"] = None
                            state["dl_no_monster_since"] = None
                            state["dl_jump_cooldown_until"] = 0.0
                            state["dl_grab_fail_since"] = None
                            state["dl_grab_start_y"] = None
                            state["dl_grab_backoff_count"] = 0
                            state["dl_grab_backoff_until"] = 0.0
                            state["dl_climb_latched"] = False
                            state["dl_climb_off_since"] = None
                            return
                        state["dl_grab_backoff_until"] = now + backoff_s
                        log(f"[双层挂机] 抓绳连续 {backoff_after} 次未成功，"
                            f"横移退避 {backoff_s:.1f}s 后重试")
            else:
                # climbing 中 / above（接近顶端）：不算脱离，清零计时
                state["dl_climb_off_since"] = None

        # 抓绳延迟补偿：小地图/识别链路约有 0.1s 滞后，直接拿当前 X 判方向会
        # “按过头”——按到误差为 0 时角色其实已经冲过绳子。用最近 0.5s 的 X
        # 轨迹估水平速度，预测滞后之后的 X 再判断方向与起跳时机。
        _lag = float(CONFIG.get("dual_layer_obs_lag_s", 0.115)) + _mm_frame_dt
        _lag = min(0.40, _lag)
        _hist = list(state.get("dl_cx_hist") or [])
        _hist.append((now, me_cx))
        while len(_hist) > 2 and now - float(_hist[0][0]) > 0.5:
            _hist.pop(0)
        state["dl_cx_hist"] = _hist[-8:]
        _vx = 0.0
        if len(_hist) >= 2:
            _dt = now - float(_hist[0][0])
            if _dt >= 0.06:
                _vx = max(-80.0, min(80.0,
                                     (me_cx - float(_hist[0][1])) / _dt))
        _pred_x_error = (None if rope_x is None
                         else (me_cx + _vx * _lag) - rope_x)

        on_rope = climbing_now or bool(state.get("dl_climb_latched"))

        if on_rope:
            # 已抓绳：只按住 up 向上爬，不按跳、不动左右。
            _dl_dir_down(state, "up")
            _dl_dir_up(state, "left")
            _dl_dir_up(state, "right")
            _dl_dir_up(state, "down")
            state["dl_grab_fail_since"] = None
            state["dl_grab_start_y"] = None
        else:
            # 没上绳：持续朝绳子 X 修正 + 按住 up，冷却到了就跳。
            # 起跳不要求 X 精确居中：曾加过「连续 2 帧 ≤2.5px 才跳」，但小地图 X
            # 抖动会让该条件几乎永不满足 → 根本不跳 → 抓不到绳。on_rope 已与 X
            # 解耦（宽容差），上绳后 X 抖动不会被推下绳，放开起跳门槛不会回到绕绳转圈。
            # 水平修正：没上绳时一直朝绳推；死区内沿用上一次方向（滞回），
            # 不要松开左右键——否则“误差很小→松开左右→原地跳”，永远够不到绳子。
            # 抓绳失败退避：连续多次"抓住又掉"后，先朝远离绳子的方向横移一段，
            # 再重新对齐起跳（退避期间不跳、不计抓绳超时），避免同一 X 反复原地跳。
            if now < float(state.get("dl_grab_backoff_until") or 0.0):
                away = "right" if x_error >= 0 else "left"   # 远离绳子：与误差同号
                _dl_dir_down(state, away)
                _dl_dir_up(state, "left" if away == "right" else "right")
                _dl_dir_down(state, "up")
                _dl_dir_up(state, "down")
                state["dl_grab_fail_since"] = now   # 退避期间不计入 6s 抓绳超时
                state["dl_grab_start_y"] = me_cy
                return
            # === 起跳对齐（方案1+2）===
            # 起跳点必须已对齐绳子(|err|<=sweet_max)：跳起来 X 就在绳上，才能满足
            # climbing 判定、累加 confirm 锁绳。若在 4~6px 处起跳，角色静止不横移，
            # 跳起来 X 仍差 4~6px → x_ok=0 → 永远不算 climbing（实测 0 次抓住）。
            # 方案2：对齐区外【持续朝绳推、不松手】，一直靠近到对齐区，绝不停在远处。
            # 方案C：方向用实测 x_error + 对齐区边界滞回，避免边界翻方向。
            sweet_max = float(CONFIG.get("dual_layer_jump_sweet_max_px", 0.6))
            _hyst = float(CONFIG.get("dual_layer_sweet_hysteresis_px", 0.3))
            # SKILL（_eff_wx）：起跳判定用“滞后补偿后的 X”，否则按到误差为 0 时
            # 角色其实已经冲过绳子。已锚定（贴绳）时直接用 0；否则用预测值并 clamp
            # ±2px，避免速度估计噪声把判定拉飞。方向选择仍用原始误差（见下）。
            if _anchor_ok:
                _xerr = 0.0
            elif _pred_x_error is not None:
                _xerr = max(-2.0, min(2.0, float(_pred_x_error)))
            else:
                _xerr = x_error
            _dir_err = x_error
            _aerr = abs(_xerr)
            _zone = state.get("dl_sweet_zone")
            if _zone == "sweet":
                # 已对齐：只有明显偏离(越过上界+滞回)才离开，避免边界抖动
                if _aerr > sweet_max + _hyst:
                    _zone = "far"
            elif _zone == "far":
                if _aerr <= sweet_max:
                    _zone = "sweet"
            else:
                _zone = "sweet" if _aerr <= sweet_max else "far"
            state["dl_sweet_zone"] = _zone

            # 松手/推绳只看"原始误差"：锚定会把 _xerr 当 0，若用它判断，
            # 2~3px 就会提前松手，最后 1~2px 没人推，起跳点永远偏。
            # 但小地图/串口/按键都有延迟：等"看到的误差"到 1.5px 时，人其实已经
            # 冲过绳子了（表现为"走到绳右边才按反方向"）。所以按 vx 做滞后补偿：
            # 判定用的误差 = 当前误差 + vx * lag，提前松手/反向刹车。
            _mag = int(CONFIG.get("dual_layer_minimap_mag", 4))
            _wpp = float(2 ** _mag)                      # 世界像素/小地图像素
            # 抓绳判定半宽（世界px）→ 小地图像素；不同地图 mag 不同，阈值自动跟着变
            _near_px = float(CONFIG.get("dual_layer_grab_world_px", 12.5)) / _wpp
            _near_px = max(0.5, min(2.0, _near_px))
            # 方向跳档：预测偏差在 near ~ dir 之间时，带方向起跳（mag4 ≈1.5px）
            _dir_px = float(CONFIG.get("dual_layer_jump_dir_world_px", 24)) / _wpp
            _dir_px = max(_near_px, min(4.0, _dir_px))
            # 帧率自适应窗口：11FPS 时一帧位移可能跨过整个窗口，near 至少要覆盖
            # 半帧位移（上限 dir_px），否则状态机永远采不到"已对齐"那一帧。
            _frame_move = abs(_vx) * _mm_frame_dt
            if _frame_move > _near_px:
                _near_px = min(_dir_px, _frame_move * 0.75)
            _lag = float(CONFIG.get("dual_layer_jump_lag_s", 0.115)) + _mm_frame_dt
            _lag = min(0.40, _lag)
            _lead_max = max(1.5, _dir_px)          # 补偿量限幅
            _lead = max(-_lead_max, min(_lead_max, _vx * _lag))
            _eff_err = x_error + _lead
            _near = abs(_eff_err) <= _near_px      # 原地跳档（≤0.8px@mag4）
            _dir_in = abs(_eff_err) <= _dir_px     # 方向跳档（≤1.5px@mag4）
            if _near:
                # ≤0.8px：松手、原地起跳，不补方向
                state["dl_grab_dir"] = None
            elif _dir_in:
                # 0.8~1.5px：方向起跳，跳的瞬间补方向 tap，不等静置
                state["dl_grab_dir"] = None
            else:
                # >1.5px：继续朝预测位置推（预测已过冲时自动反向刹车）
                state["dl_grab_dir"] = "left" if _eff_err >= 0 else "right"

            # 方案A：起跳方向门控。只有"速度朝绳（vx 与误差异号）"或"接近静止
            # （|vx|<=vx_tol）"才允许起跳；仍在朝远离绳方向高速移动时不起跳，
            # 否则起跳必然朝反方向飞离绳子（日志：旧逻辑 64% 甜区起跳是背离方向）。
            _vx_tol = float(CONFIG.get("dual_layer_jump_vx_tol_px_s", 2.5))
            _vx_toward = (abs(_vx) <= _vx_tol) or (_dir_err * _vx < 0)

            # 起跳触发条件：甜区内 或 甜区外停留超时兜底
            _in_sweet = (_zone == "sweet")
            if _in_sweet:
                state["dl_outside_sweet_since"] = None   # 在甜区，重置"在外面多久"计时
            elif state.get("dl_outside_sweet_since") is None:
                state["dl_outside_sweet_since"] = now     # 刚走到甜区外，开始计时
            _sweet_timeout = float(CONFIG.get("dual_layer_jump_sweet_timeout_s", 1.5))
            _jump_overdue = (state.get("dl_outside_sweet_since") is not None
                             and now - float(state["dl_outside_sweet_since"]) >= _sweet_timeout)

            # 方案B：超时兜底但仍在高速背离绳 → 先强制松手刹车。刹车用独立计时
            # （dl_force_brake_at，不受方向键恢复影响），满 force_settle 后无论 vx
            # 都硬跳一次——否则 near 区一"背离"就被强制松手、速度一降又恢复方向键，
            # 会在"刹车↔按方向"之间无限摇摆、永远不跳。
            _brake_at = state.get("dl_force_brake_at")
            if _jump_overdue and not _vx_toward:
                if _brake_at is None:
                    state["dl_force_brake_at"] = now
                    _brake_at = now
            else:
                state["dl_force_brake_at"] = None
                _brake_at = None
            _force_settle = float(CONFIG.get("dual_layer_jump_force_settle_s", 0.3))
            _braking = (_brake_at is not None
                        and now - float(_brake_at) < _force_settle)
            if _braking:
                state["dl_grab_dir"] = None      # 刹车中：强制松手减小横向惯性

            # 按 up 的条件：已锁绳 / X 对齐(贴绳可向上滑) / 在甜区内(准备起跳蓄力)。
            # X 没对齐且在横向退避时不按 up，避免角色在地面被持续往上推、走出地图
            # （旧版贴绳 |err|<=0.1 时按 up 是沿绳爬；甜点退到 4~6px 没抓住时按 up
            #  是在地面走，实测把角色推出当前地图，realme 检掉到 0%）。
            _hold_up = (state.get("dl_climb_latched")
                        or _climb_x_ok
                        or _in_sweet
                        or now < float(state.get("dl_jump_up_until") or 0.0))
            grab_dir = state.get("dl_grab_dir")
            if grab_dir in ("left", "right"):
                _dl_dir_down(state, grab_dir)
                _dl_dir_up(state, "right" if grab_dir == "left" else "left")
            else:
                _dl_dir_up(state, "left")
                _dl_dir_up(state, "right")
            if _hold_up:
                _dl_dir_down(state, "up")
            else:
                _dl_dir_up(state, "up")
            _dl_dir_up(state, "down")

            # 方案B：松手静置计时（仅持续松手时累加），供起跳前等惯性衰减。
            if grab_dir is None:
                if state.get("dl_sweet_hold_since") is None:
                    state["dl_sweet_hold_since"] = now
                _hold_s = now - float(state["dl_sweet_hold_since"])
            else:
                state["dl_sweet_hold_since"] = None
                _hold_s = 0.0

            # 起跳放行：
            #   甜区：松手 >= settle 且 速度不背离绳（A+B 双重门控）；
            #   超时兜底：刹车满 force_settle（_braking=False）后硬跳。
            _settle = float(CONFIG.get("dual_layer_jump_settle_s", 0.15))
            # 两档起跳（都用滞后补偿后的 _eff_err）：
            #   原地跳：|判定X| <= near，松手静置 >= settle 且速度不背离；
            #   方向跳：near < |判定X| <= dir，立即带方向起跳，不等静置。
            _can_jump = ((_near and _hold_s >= _settle and _vx_toward)
                         or (_dir_in and not _near)
                         or (_jump_overdue and not _braking
                             and abs(_eff_err) <= max(_dir_px, 1.25)))
            if (now >= state.get("dl_jump_cooldown_until", 0)
                    and _can_jump):
                state["dl_jump_from_y"] = me_cy          # 记录起跳前 Y，用于判断是否真上升
                # 诊断：起跳后 1s 内逐帧打印 me/rise/rope_top/rope_bot
                state["dl_dbg_jump_y0"] = me_cy
                state["dl_dbg_jump_t0"] = now
                state["dl_dbg_jump_until"] = now + 1.0
                state["dl_last_jump_at"] = now
                # 起跳后 150ms 内保持按上：刚离地时还没贴到绳，提前松开会掉回去
                state["dl_jump_up_until"] = now + 0.15
                state["dl_outside_sweet_since"] = None   # 起跳后重置"在甜区外"计时
                state["dl_force_brake_at"] = None        # 起跳后清刹车计时
                # SKILL 原子组合键：起跳这一下必须带“上”，否则是无方向空跳（抓不到绳）。
                # 甜区内 up 本来就按着；far 区/刹车中 up 是松的，这里补按一下，
                # 下一帧按 _hold_up 重算会自动松开，不会长时间按住把角色推出地图。
                if "up" not in state.get("dl_dirs", set()):
                    _dl_dir_down(state, "up")
                # 贴绳（_near）直接"上+跳"，不补方向；只有超时兜底、误差仍 >近阈值
                # 时才补一个朝绳的方向短 tap（与跳键按住时长重叠）。
                _tap_dir = grab_dir
                _tap_added = False
                if _tap_dir is None and not _near:
                    _tap_dir = "left" if _eff_err >= 0 else "right"
                    _dl_dir_down(state, _tap_dir)
                    _tap_added = True
                _dl_jump(state, grab=True)
                if _tap_added:
                    _dl_dir_up(state, _tap_dir)
                cool = _rand_s(CONFIG["dual_layer_jump_cooldown_s"])
                # 冷却不少于 grab_settle：保证起跳后有足够时间观察是否真的抓住绳子
                state["dl_jump_cooldown_until"] = now + max(cool, grab_settle)
                # 可见诊断（节流 0.8s）：确认起跳确实发生、当前 X 误差与 Y。
                if now - float(state.get("dl_jump_log_at") or 0.0) >= 0.8:
                    _sweet_txt = ("近跳" if _near
                                  else ("方向跳" if _dir_in
                                        else f"强制(超时{_sweet_timeout:.1f}s)"))
                    # vxdir 便于验证方向门控：朝绳/静止=方向正确，背离=被拦下过
                    _vxdir_txt = ("静止" if abs(_vx) <= _vx_tol
                                  else ("朝绳" if _dir_err * _vx < 0 else "背离"))
                    log(f"[双层挂机] 起跳抓绳[{_sweet_txt}]：me_cx={me_cx:.1f} "
                        f"rope_x={rope_x:.1f} 误差={x_error:+.1f}px "
                        f"补偿={_lead:+.1f}px 判定X={_eff_err:+.1f}px "
                        f"near={_near_px:.2f}(mag{_mag}) "
                        f"fps={_mm_fps:.1f} lag={_lag:.2f}s "
                        f"vx={_vx:+.1f} vxdir={_vxdir_txt} "
                        f"zone={_zone} hold={_hold_s:.2f}s me_cy={me_cy:.1f}")
                    state["dl_jump_log_at"] = now

            # 抓绳失败兜底：长时间上不去且 Y 无上升 → 放弃本次切层回 IDLE，
            # 让寻怪/打怪接管，避免卡在切层 25s 无视怪物。
            grab_to = _jit_s(state, "grab_timeout",
                             CONFIG.get("dual_layer_grab_timeout_s", 6.0), 6.0,
                             seed=state.get("dl_grab_fail_since"))
            if state.get("dl_grab_fail_since") is None:
                state["dl_grab_fail_since"] = now
                state["dl_grab_start_y"] = me_cy
            elif (now - state["dl_grab_fail_since"] >= grab_to
                  and me_cy >= float(state.get("dl_grab_start_y") or me_cy) - 0.5):
                # 抓绳失败统一计数（包括“从未锁绳”）：连续失败先横移退避换落点，
                # 退避次数用尽再拉黑该绳，避免每 4s 原地重试同一根绳。
                state["dl_grab_cycle"] = int(state.get("dl_grab_cycle") or 0) + 1
                _do_backoff = False
                _do_block = False
                if int(state["dl_grab_cycle"]) >= backoff_after:
                    _bc = int(state.get("dl_grab_backoff_count") or 0) + 1
                    state["dl_grab_backoff_count"] = _bc
                    state["dl_grab_cycle"] = 0
                    if _bc > max_backoffs:
                        _do_block = True
                    else:
                        _do_backoff = True
                log(f"[双层挂机] 抓绳 {grab_to:.0f}s 未成功（me_cy 无上升）"
                    + ("，拉黑该绳回 IDLE" if _do_block else
                       ("，横移退避后重试" if _do_backoff else "，回 IDLE")))
                _dl_release_dirs(state)
                state["dl_phase"] = "IDLE"
                state["dl_no_monster_since"] = None
                state["dl_jump_cooldown_until"] = 0.0
                state["dl_x_align_count"] = 0
                state["dl_x_align_seq"] = None
                state["dl_grab_fail_since"] = None
                state["dl_grab_start_y"] = None
                state["dl_climb_latched"] = False
                state["dl_climb_off_since"] = None
                state["dl_grab_rose_confirm"] = 0
                state["dl_grab_rose_last_seq"] = None
                state["dl_switch_from_y"] = None
                state["dl_drop_no_rope"] = False
                state["dl_active_rope"] = None
                state["dl_jump_from_y"] = None
                if _do_block:
                    if (rope_x is not None and top_y is not None
                            and bot_y is not None):
                        _rkey_s = (round(float(rope_x), 1),
                                   round(float(top_y), 1),
                                   round(float(bot_y), 1))
                        _block_s = _rand_s(
                            CONFIG.get("dual_layer_tp_block_s", 12.0), 12.0)
                        state.setdefault("dl_rope_blocked", {})[_rkey_s] = (
                            now + _block_s)
                    state["dl_grab_backoff_count"] = 0
                    state["dl_grab_backoff_until"] = 0.0
                elif _do_backoff:
                    state["dl_grab_backoff_until"] = now + backoff_s
                else:
                    state["dl_grab_backoff_until"] = 0.0
                return

        # 爬绳中被撞下绳：X 突然横移 → 立刻松开上键，不再按着 up 贴墙/走出地图。
        # 正常爬绳 X 几乎不动，只有被撞/掉绳才会单帧横移超过阈值。
        if state.get("dl_climb_latched"):
            _seen_x = state.get("dl_climb_seen_x")
            _xj_px = max(1.5, float(CONFIG.get(
                "dual_layer_climb_x_jump_world_px", 40.0))
                / (2.0 ** int(CONFIG.get("dual_layer_minimap_mag", 4))))
            if (_seen_x is not None
                    and abs(me_cx - float(_seen_x)) > _xj_px):
                log(f"[双层挂机] 爬绳中 X 突变（{float(_seen_x):.1f}→{me_cx:.1f}"
                    f"，阈值 {_xj_px:.1f}px），判定被撞下绳，松开上键")
                _dl_release_dirs(state)
                state["dl_climb_latched"] = False
                state["dl_climb_seen_x"] = None
                state["dl_climb_confirm"] = 0
                state["dl_climb_last_seq"] = None
                state["dl_grab_rose_confirm"] = 0
                state["dl_grab_rose_last_seq"] = None
                state["dl_grab_cycle"] = 0
                state["dl_rope_still_since"] = None
                state["dl_rope_still_y"] = None
                state["dl_jump_cooldown_until"] = now + 0.4
                state["dl_phase"] = "IDLE"
                state["dl_phase_enter_at"] = now
                return
            state["dl_climb_seen_x"] = (me_cx if _seen_x is None
                                        else 0.7 * float(_seen_x) + 0.3 * me_cx)

        # 爬绳停滞逃生：按住 up 但 Y 连续不动 → 判定爬绳无效，改向下 下+跳
        rope_stall_s = _jit_s(state, "rope_stall",
                              CONFIG.get("dual_layer_rope_stall_s", 2.0), 2.0,
                              seed=state.get("dl_rope_still_since"))
        if on_rope:
            _still_y = state.get("dl_rope_still_y")
            if (_still_y is None
                    or abs(me_cy - float(_still_y)) >= 1.0):
                state["dl_rope_still_since"] = now
                state["dl_rope_still_y"] = me_cy
                state["dl_rope_stall_recover_n"] = 0
            elif now - float(state.get("dl_rope_still_since") or now) >= rope_stall_s:
                # 姿态仍是"中间"（或暂时没有新的姿态结果）时，说明人还挂在绳上，
                # 只是这一刻没有位移：继续按住 up 并重发一次，不松键、不拉黑。
                # 只有姿态明确变成非中间，才松上键走下面原有的失败处理。
                _pose_ttl = float(CONFIG.get("realme_facing_ttl_s", 1.5))
                _pose_age = now - float(state.get("realme_facing_model_at") or 0.0)
                _pose_fresh = (state.get("realme_facing_model") is not None
                               and _pose_age <= _pose_ttl)
                _pose_mid = bool(_pose_fresh
                                 and state.get("realme_facing_model") == "middle")
                if _pose_mid or not _pose_fresh:
                    _recover_n = int(state.get("dl_rope_stall_recover_n") or 0) + 1
                    state["dl_rope_stall_recover_n"] = _recover_n
                    _recover_max = max(1, int(CONFIG.get("multi_layer_rope_stall_recovers", 3)))
                    if _recover_n <= _recover_max:
                        _dl_dir_up(state, "up")
                        sleep(_human_hold_s(0.02, sigma=0.25))
                        _dl_dir_down(state, "up")
                        state["dl_rope_still_since"] = now
                        state["dl_rope_still_y"] = me_cy
                        if now - float(state.get("dl_rope_still_log_at") or 0.0) >= 2.0:
                            state["dl_rope_still_log_at"] = now
                            log(f"[双层挂机] 在绳上 Y 连续 {rope_stall_s:.0f}s 不动"
                                f"（me_cy={me_cy:.1f}，姿态="
                                f"{state.get('realme_facing_model') or '无'}"
                                f" age={_pose_age:.2f}s），姿态未变，重发 up "
                                f"（{_recover_n}/{_recover_max}）")
                        return
                    log(f"[双层挂机] 爬绳停滞已连续重发 up {_recover_max} 次仍无位移，"
                        "按爬绳失败处理，不再无限保持")
                else:
                    state["dl_rope_stall_recover_n"] = 0
                _up_stall = (mode == "multi_layer"
                             and str(state.get("ml_dir") or "down") == "up")
                # 在下层爬绳却上不去（日志里常见 me_cy≈36.5 反复假抓）：
                # 此时「下+跳」等于空转——层判定本来就是 lower，DROP_DOWN 第一帧
                # 就会判“已下到下层”回 IDLE，再重选同一根绳，形成死循环。
                # 所以统一拉黑该绳一段时间并回 IDLE，换入口或等冷却。
                _block_rope = _up_stall or (layer == "lower")
                log(f"[双层挂机] 在绳上 Y 连续 {rope_stall_s:.0f}s 不动"
                    f"（me_cy={me_cy:.1f}，姿态="
                    f"{state.get('realme_facing_model') or '无'}），姿态已改变，判定爬绳无效，"
                    + ("回 IDLE 换入口" if _up_stall else
                       ("拉黑当前绳子回 IDLE" if _block_rope else "改向下 下+跳")))
                _dl_release_dirs(state)
                state["dl_rope_still_since"] = None
                state["dl_rope_still_y"] = None
                state["dl_climb_latched"] = False
                state["dl_climb_confirm"] = 0
                state["dl_climb_last_seq"] = None
                state["dl_grab_rose_confirm"] = 0
                state["dl_grab_rose_last_seq"] = None
                state["dl_grab_cycle"] = 0
                state["dl_grab_backoff_count"] = 0
                state["dl_grab_backoff_until"] = 0.0
                state["dl_grab_fail_since"] = None
                state["dl_grab_start_y"] = None
                state["dl_drop_no_rope"] = True
                state["dl_prepare_first_y"] = me_cy
                state["dl_prepare_jumps"] = 0
                state["dl_prepare_down_at"] = None
                state["dl_drop_shift_until"] = None
                state["dl_drop_shift_dir"] = None
                state["dl_switch_from_y"] = me_cy
                state["dl_transition_dir"] = "down"
                state["dl_jump_cooldown_until"] = now + 0.3
                state["dl_stuck_first_y"] = None
                state["dl_stuck_first_at"] = None
                state["dl_phase_enter_at"] = now
                if _block_rope:
                    if (rope_x is not None and top_y is not None
                            and bot_y is not None):
                        _rkey = (round(float(rope_x), 1),
                                 round(float(top_y), 1),
                                 round(float(bot_y), 1))
                        _block_s = _rand_s(CONFIG.get("dual_layer_tp_block_s", 20.0), 20.0)
                        state.setdefault("dl_rope_blocked", {})[_rkey] = now + _block_s
                        log(f"[双层挂机] 拉黑绳子 X={rope_x:.1f} "
                            f"{_block_s:.0f}s，换其他入口")
                    state["dl_phase"] = "IDLE"
                    state["dl_landed_at"] = None
                    state["dl_no_monster_since"] = None
                    state["dl_switch_from_y"] = None
                    state["dl_transition_dir"] = None
                    state["dl_drop_no_rope"] = False
                    state["ml_pause_until"] = now + 1.0
                else:
                    state["dl_drop_from_layer"] = layer
                    state["dl_phase"] = "DROP_DOWN"
                return
        else:
            state["dl_rope_still_since"] = None
            state["dl_rope_still_y"] = None

        # 卡住检测：只记录，不补跳（在绳子上补跳 = 松手掉下去）
        if state.get("dl_stuck_first_at") is None:
            state["dl_stuck_first_y"] = me_cy
            state["dl_stuck_first_at"] = now
        elif now - state["dl_stuck_first_at"] >= stuck_y_window_s:
            if on_rope and abs(me_cy - state["dl_stuck_first_y"]) < stuck_y_min_px:
                log(f"[双层挂机] 在绳子上但 Y 不动（me_cy={me_cy:.1f}），保持按住 up 等待")
            state["dl_stuck_first_y"] = me_cy
            state["dl_stuck_first_at"] = now

        # 往上爬：到顶只看外层姿态 —— 本次爬绳确实见过"中间"（爬绳姿态），
        # 随后"中间"消失（变为其他姿态）并持续 0.25s，即判到顶。
        # 不再用小地图几何（me_bottom/me_cy vs top_y）：黄菱形中心停在 top_y 时，
        # 下边缘永远高于 top_y，会永远判不到顶，3s 停滞后又下跳形成死循环。
        _mid_ttl = float(CONFIG.get("realme_facing_ttl_s", 1.5))
        _mid_now = (
            state.get("realme_facing_model") == "middle"
            and now - float(state.get("realme_facing_model_at") or 0.0)
            <= _mid_ttl)
        # 爬绳诊断（10s 节流）：确认到顶判定卡在哪一环
        if (state.get("dl_climb_latched")
                and now - float(state.get("dl_climb_diag_at") or 0.0) >= 10.0):
            state["dl_climb_diag_at"] = now
            log(f"[双层挂机][诊断] 爬绳中 me_cy={me_cy:.1f} latched=1 "
                f"saw_mid={int(bool(state.get('dl_climb_saw_mid')))} "
                f"姿态={state.get('realme_facing_model') or '无'} "
                f"age={now - float(state.get('realme_facing_model_at') or 0.0):.2f}s "
                f"mid_now={int(bool(_mid_now))}")
        if (state.get("dl_climb_latched") and state.get("dl_climb_saw_mid")
                and not _mid_now):
            if state.get("dl_mid_off_since") is None:
                state["dl_mid_off_since"] = now
        else:
            state["dl_mid_off_since"] = None
        if (state.get("dl_climb_latched") and state.get("dl_climb_saw_mid")
                and state.get("dl_mid_off_since") is not None
                and now - float(state["dl_mid_off_since"]) >= 0.25):
            log(f"[双层挂机] 往上爬：外层姿态从中间切成其他"
                f"（已离开中间 {now - float(state['dl_mid_off_since']):.2f}s），"
                f"判定到顶（me_cy={me_cy:.1f}），对齐等待稳定")
            _dl_release_dirs(state)
            state["dl_y_stable_count"] = 0
            state["dl_last_rm_y"] = None
            state["dl_jump_cooldown_until"] = 0.0
            state["dl_climb_latched"] = False
            state["dl_climb_off_since"] = None
            state["dl_mid_off_since"] = None
            state["dl_climb_confirm"] = 0
            state["dl_climb_last_seq"] = None
            state["dl_grab_rose_confirm"] = 0
            state["dl_grab_rose_last_seq"] = None
            state["dl_grab_cycle"] = 0
            state["dl_grab_backoff_count"] = 0
            state["dl_grab_backoff_until"] = 0.0
            state["dl_transition_dir"] = "up"     # 本次是下层→上层（爬绳）
            state.pop("dl_align_samples", None)    # 新一次切层，别复用上一轮稳定样本
            state["dl_phase"] = "ALIGN"
            state["dl_phase_enter_at"] = now
        return

    # ============================================================
    # ALIGN: 对齐阶段，等黄菱形 Y 稳定
    # ============================================================
    if phase == "ALIGN":
        # ALIGN 超时兜底
        if now - enter_at > align_timeout_s:
            log(f"[双层挂机] ALIGN 超过 {align_timeout_s:.0f}s，强制结束回 IDLE")
            _fail_kind = ("drop" if state.get("dl_transition_dir") == "down"
                          else ("tp" if isinstance(state.get("dl_tp_target"), dict)
                                else "rope"))
            _failed_connector = _dl_block_failed_connector(state, _fail_kind, now)
            if _failed_connector:
                log(f"[双层挂机] ALIGN 未完成，{_failed_connector}")
            _dl_release_dirs(state)
            state["dl_y_stable_count"] = 0
            state["dl_last_rm_y"] = None
            state["dl_align_samples"] = []
            state["dl_switch_from_y"] = None
            state["dl_transition_dir"] = None
            state["dl_active_rope"] = None
            state["dl_tp_target"] = None
            state["dl_drop_target"] = None
            state["dl_drop_used"] = None
            state["dl_no_monster_since"] = None
            state["dl_phase"] = "IDLE"
            state["dl_phase_enter_at"] = now
            return

        # 切层后的稳定等待不再干等：先按住攻击键，Y 稳定后立刻接着打
        if not state.get("jc_suppress"):
            _attack_key_hold(state)

        # 仅新的小地图识别帧进入稳定窗口；同一快照重复轮询不计帧。
        # 稳定性按整个时间窗的 Y 极差判断，避免持续同向漂移被误判为稳定。
        needed = max(1, int(CONFIG.get("dual_layer_y_stable_frames", 3)))
        window_s = max(0.0, _jit_s(state, "y_stable",
                                   CONFIG.get("dual_layer_y_stable_window_s", 0.6),
                                   0.6))
        samples = state.setdefault("dl_align_samples", [])
        seq = getattr(mm, "seq", None)
        stamp = ("seq", seq) if seq is not None else ("ts", getattr(mm, "ts", None))
        new_sample = not samples or samples[-1][0] != stamp
        stable = False
        if new_sample:
            # 识别断流超过一个窗口后重新累计，避免把断流前后的样本拼在一起。
            if samples and window_s > 0.0 and now - samples[-1][1] > window_s:
                samples.clear()
            samples.append((stamp, now, float(me_cy)))
            if len(samples) > 1200:  # ALIGN 有超时，再限制一次异常输入下的内存上限
                del samples[:-1200]
            recent = ([item for item in samples if item[1] >= now - window_s]
                      if window_s > 0.0 else samples[-needed:])
            state["dl_y_stable_count"] = len(samples)
            elapsed = now - samples[0][1] if samples else 0.0
            ys = [item[2] for item in recent]
            stable = (len(samples) >= needed
                      and (window_s <= 0.0 or elapsed >= window_s)
                      and max(ys) - min(ys) <= stable_y_tol)

        # 外层模型从“中间”（爬绳姿态）变回左/右，连续 2 个新帧，且层判定=upper：
        # 说明已经站上上层平台，不必再等 0.6s 的 Y 稳定窗。
        # 加严：本次爬绳必须真的见过“中间”，没见过的（模型没报出来）不走这条加速，
        # 继续按 Y 稳定窗判定，避免把“从未进入爬绳姿态”也当成“已切走”。
        _align_ttl = float(CONFIG.get("realme_facing_ttl_s", 1.5))
        _align_mid = (
            state.get("realme_facing_model") == "middle"
            and now - float(state.get("realme_facing_model_at") or 0.0)
            <= _align_ttl)
        if _align_mid:
            state["dl_align_mid_clear"] = 0
            state["dl_align_mid_seq"] = None
        elif (state.get("dl_climb_saw_mid")
              and seq is not None and seq != state.get("dl_align_mid_seq")):
            state["dl_align_mid_seq"] = seq
            state["dl_align_mid_clear"] = int(
                state.get("dl_align_mid_clear") or 0) + 1
        if (not stable
                and layer == "upper"
                and state.get("dl_switch_from_y") is not None
                and int(state.get("dl_align_mid_clear") or 0) >= 2):
            stable = True
            log("[双层挂机] 外层姿态已离开中间且层判定=upper，"
                "跳过 Y 稳定等待")

        if stable or top_y is None:
            state["dl_climb_saw_mid"] = False   # 本轮爬绳结束，标记不复用
            # 记录切层后在绳子哪一侧（用边缘判定整个菱形位置）；
            # 没有绳子（纯瞬移点/原地跳下）时不做绳子几何判断。
            if top_y is not None and bot_y is not None:
                if me_top > bot_y:
                    state["dl_last_cross_dir"] = "below"   # 切完整个菱形在下层
                elif me_bottom < top_y:
                    state["dl_last_cross_dir"] = "above"   # 切完整个菱形在上层
                else:
                    state["dl_last_cross_dir"] = ("below" if me_cy >= mid_y
                                                  else "above")
            else:
                state["dl_last_cross_dir"] = None
            # 校验切层是否真的发生：Y 必须沿 transition_dir 变化 ≥min_switch_px，
            # 否则视为假切层（还在同一层，典型如抓绳误判后 Y 没动），不宣告完成，
            # 回 IDLE 让它重新选入口重试，避免在原地僵住。
            from_y = state.get("dl_switch_from_y")
            tdir = state.get("dl_transition_dir")
            min_switch_px = float(CONFIG.get("dual_layer_min_switch_px", 6.0))
            _layer_pair_known = False
            if mode == "multi_layer" and ml_levels:
                # 多层：优先看“层号是否变化”。同一层内掉 6px（小台阶/边缘）
                # 不再误判为切层成功；层号不可比时才退回 Y 位移阈值。
                target_layer = None
                min_switch_px = float(CONFIG.get("multi_layer_min_switch_px", 6.0))
                _from_lvl = (_ml_level_of(float(from_y), ml_levels)
                             if from_y is not None else None)
                layer_confirmed = False
                if _from_lvl is not None and ml_level is not None:
                    _layer_pair_known = True
                    if tdir == "up":
                        layer_confirmed = int(ml_level) < int(_from_lvl)
                    elif tdir == "down":
                        layer_confirmed = int(ml_level) > int(_from_lvl)
                    else:
                        layer_confirmed = int(ml_level) != int(_from_lvl)
            else:
                target_layer = ("upper" if tdir == "up"
                                else ("lower" if tdir == "down" else None))
                # 判层已确认落到目标层时直接算成功：不同地图两层间距可能只有 5~6px，
                # 只按 10px 的 Y 位移卡会把真实切层误判成失败（实机已出现 23.3→17.5
                # 被误判）。Y 阈值只作为判层不可用时的兜底。
                layer_confirmed = bool(target_layer and layer == target_layer)
                # 向上切层再加一道：层判定可能被跳跃顶点抖成 upper，必须 Y 真的
                # 上升至少 min_up_px，否则按假切层处理回 IDLE 重试。
                if tdir == "up" and layer_confirmed:
                    _min_up = float(
                        CONFIG.get("dual_layer_min_up_switch_px", 4.0))
                    if (from_y is None
                            or me_cy > float(from_y) - _min_up):
                        layer_confirmed = False
            fake_switch = False
            if from_y is not None and tdir and not layer_confirmed:
                if _layer_pair_known:
                    # 层号可比时不接受 Y 兜底：同层内移动再远也不是切层，
                    # 反向换层更不能算成功。
                    fake_switch = True
                elif tdir == "up" and me_cy > float(from_y) - min_switch_px:
                    fake_switch = True
                elif tdir == "down" and me_cy < float(from_y) + min_switch_px:
                    fake_switch = True
            if fake_switch:
                log(f"[双层挂机] 切层失败：Y 未明显变化（当前 {me_cy:.1f}，切层前 "
                    f"{float(from_y):.1f}，方向={tdir}，阈值 {min_switch_px:.0f}px），"
                    f"可能仍在同一层，回 IDLE 重试")
                _fail_kind = ("drop" if tdir == "down"
                              else ("tp" if isinstance(state.get("dl_tp_target"), dict)
                                    else "rope"))
                _failed_connector = _dl_block_failed_connector(state, _fail_kind, now)
                if _failed_connector:
                    log(f"[双层挂机] 假切层，{_failed_connector}，避免立即重选同一入口")
                _dl_release_dirs(state)
                state["dl_phase"] = "IDLE"
                state["dl_phase_enter_at"] = now
                state["dl_y_stable_count"] = 0
                state["dl_last_rm_y"] = None
                state["dl_align_samples"] = []
                state["dl_no_monster_since"] = None
                state["dl_switch_from_y"] = None
                state["dl_transition_dir"] = None
                state["dl_active_rope"] = None
                state["dl_tp_target"] = None
                state["dl_drop_target"] = None
                state["dl_rope_still_since"] = None
                state["dl_rope_still_y"] = None
                state["dl_drop_chain"] = 0
                state["dl_drop_used"] = None
                return
            # 落到另一个下跳点 → 继续往下跳（支持多级下落）；有次数上限防死循环
            chain_n = int(state.get("dl_drop_chain") or 0)
            chain_max = int(CONFIG.get("dual_layer_drop_chain_max", 3))
            chained = None
            if tdir == "down" and chain_n < chain_max:
                cpx = float(CONFIG.get("dual_layer_drop_chain_px", 8.0))
                cpy = float(CONFIG.get("dual_layer_drop_chain_py", 8.0))
                used = state.get("dl_drop_used")
                for _dp in drops:
                    try:
                        dpx = float(_dp["x"])
                        dpy = float(_dp["y"])
                    except (TypeError, ValueError, KeyError):
                        continue
                    if (used is not None
                            and abs(dpx - float(used[0])) < 0.5
                            and abs(dpy - float(used[1])) < 0.5):
                        continue          # 跳过刚刚用过的那个点
                    if abs(me_cx - dpx) <= cpx and abs(me_cy - dpy) <= cpy:
                        chained = (_dp, dpx, dpy)
                        break
            if chained is not None:
                _dp, dpx, dpy = chained
                dxp = dpx - me_cx
                drop_arrive = float(CONFIG.get("dual_layer_drop_arrive_px", 6.0))
                _dl_release_dirs(state)
                state["dl_drop_used"] = (dpx, dpy)
                state["dl_drop_chain"] = chain_n + 1
                state["dl_drop_target"] = (
                    {"x": dpx, "y": dpy, "at": now}
                    if abs(dxp) > drop_arrive else None)
                state["dl_prepare_first_y"] = me_cy
                state["dl_prepare_jumps"] = 0
                state["dl_prepare_down_at"] = None
                state["dl_drop_no_rope"] = True
                state["dl_drop_shift_until"] = None
                state["dl_drop_shift_dir"] = None
                state["dl_switch_from_y"] = me_cy
                state["dl_transition_dir"] = "down"
                state["dl_jump_cooldown_until"] = now + 0.35
                state["dl_y_stable_count"] = 0
                state["dl_last_rm_y"] = None
                state["dl_drop_from_layer"] = layer
                state["dl_phase"] = ("MOVE_TO_DROP"
                                     if abs(dxp) > drop_arrive else "DROP_DOWN")
                state["dl_phase_enter_at"] = now
                if abs(dxp) > drop_arrive:
                    log(f"[双层挂机] 落到下跳点层 ({me_cx:.1f},{me_cy:.1f})，"
                        f"走向下跳点 ({dpx:.1f},{dpy:.1f}) 继续下跳"
                        f"（第 {chain_n + 1}/{chain_max} 次）")
                else:
                    log(f"[双层挂机] 落到下跳点 ({dpx:.1f},{dpy:.1f})，继续下跳"
                        f"（第 {chain_n + 1}/{chain_max} 次）")
                return
            # 向上爬绳到顶后，若几何上仍挂在绳上，先补一次短跳下绳再回 IDLE。
            # 方向优先取同层最近下跳点/安全区所在的一侧；都没有时沿抓绳方向。
            # 只执行一次，下绳后重新积累 ALIGN 稳定帧，避免带方向连跳。
            if (tdir == "up" and not state.get("dl_dismount_done")
                    and _physical_rope_info is not None
                    and _physical_rope_info[1] == "climbing"
                    and abs(me_cx - float(_physical_rope_info[0]["x"]))
                    <= _climb_x_tol):
                _exit_dir = None
                _exit_points = []
                for _dp in drops:
                    try:
                        if abs(float(_dp["y"]) - me_cy) <= float(
                                CONFIG.get("dual_layer_drop_chain_py", 12.0)):
                            _exit_points.append(float(_dp["x"]))
                    except (TypeError, ValueError, KeyError):
                        continue
                if _exit_points:
                    _exit_x = min(_exit_points, key=lambda x: abs(x - me_cx))
                    _exit_dir = "right" if _exit_x >= me_cx else "left"
                elif safe_zones:
                    try:
                        _zone = min(
                            safe_zones,
                            key=lambda z: abs(float(z.get("x", 0.0))
                                              + float(z.get("w", 0.0)) / 2.0 - me_cx))
                        _zone_cx = (float(_zone.get("x", 0.0))
                                    + float(_zone.get("w", 0.0)) / 2.0)
                        _exit_dir = "right" if _zone_cx >= me_cx else "left"
                    except (AttributeError, TypeError, ValueError):
                        _exit_dir = None
                if _exit_dir not in ("left", "right"):
                    _exit_dir = (state.get("dl_grab_dir")
                                 if state.get("dl_grab_dir") in ("left", "right")
                                 else "right")
                state["dl_dismount_done"] = True
                log(f"[双层挂机] 到顶后仍挂在绳上，按 {_exit_dir}+跳跃 短跳下绳，"
                    "稳定后再回 IDLE")
                _dl_release_dirs(state)
                state["dl_on_rope"] = False
                _dl_dir_down(state, _exit_dir)
                _dl_jump(state, grab=True)
                _dl_dir_up(state, _exit_dir)
                _dl_release_dirs(state)
                state["dl_align_samples"] = []
                state["dl_y_stable_count"] = 0
                state["dl_phase_enter_at"] = now
                return
            log(f"[双层挂机] 黄菱形 Y 稳定（{me_cy:.1f}），切层完成进入 IDLE（有怪立刻打；无怪持续 {idle_wait_s:.0f}s 才切另一侧）")
            _dl_release_dirs(state)
            state["dl_phase"] = "IDLE"
            state["dl_drop_chain"] = 0
            state["dl_drop_used"] = None
            state["dl_y_stable_count"] = 0
            state["dl_last_rm_y"] = None
            state["dl_landed_at"] = now          # 落地时间（保护期内不切层）
            state["dl_landed_until"] = now + (
                _rand_s(CONFIG.get("dual_layer_post_switch_pause_s",
                                   (0.2, 0.6)))
                if CONFIG.get("human_enabled", False) else 1.0)
            state["dl_no_monster_since"] = None   # 重置没怪计时器
            state["dl_idle_wait_eff"] = None
            state["dl_hesitate_until"] = None
            state["dl_active_rope"] = None
            state["dl_tp_target"] = None
            state["dl_drop_no_rope"] = False
            state["dl_drop_shift_until"] = None
            state["dl_drop_shift_dir"] = None
            state["dl_tp_settle_until"] = None
            state["dl_tp_nudge_until"] = None
            return

        if top_y is None or bot_y is None:
            # 没有绳子几何：稳定前只保持松键等待
            _dl_dir_up(state, "up")
            _dl_dir_up(state, "down")
            return

        # 对齐阶段：菱形边缘硬边界判定
        if me_top > bot_y:
            # 整个菱形在下层平台 → 松键不动
            _dl_dir_up(state, "up")
            _dl_dir_up(state, "down")
        elif me_bottom < top_y:
            # 整个菱形在上层平台 → 松键不动
            _dl_dir_up(state, "up")
            _dl_dir_up(state, "down")
        elif me_cy >= mid_y:
            # 在绳子下半段：只有「上层→下层」才允许按 down；向上切层时不再按上/下
            if state.get("dl_transition_dir") == "down":
                _dl_dir_down(state, "down")
            else:
                _dl_dir_up(state, "down")
            _dl_dir_up(state, "up")
        else:
            # 在绳子上半段：只有「下层→上层」（爬绳/瞬移）才允许按 up；
            # 其它情况（尤其上层→下层）一律不按上
            if state.get("dl_transition_dir") == "up":
                _dl_dir_down(state, "up")
            else:
                _dl_dir_up(state, "up")
            _dl_dir_up(state, "down")
        return

    # ============================================================
    # end of _dual_layer_tick

    # 未知 phase → 复位
    _dl_release_dirs(state)
    state["dl_phase"] = "IDLE"


def _reset_dual_layer_runtime(state, reason):
    """模式或小地图/安全区配置变化时，释放输入并清除旧阶段。"""
    _release_inputs(state, reason)
    _patrol_clear_lock(state, reason)
    for key in (
            "patrol_group_move", "patrol_combat_plan",
            "dl_phase_enter_at", "dl_no_monster_since", "dl_rm_missing_since",
            "dl_prepare_first_y", "dl_prepare_jumps", "dl_prepare_down_at",
            "dl_y_stable_start", "dl_last_rm_y", "dl_align_samples",
            "dl_landed_at", "dl_jump_cooldown_until", "dl_stuck_first_y",
            "dl_stuck_first_at", "dl_stuck_last_warn", "dl_last_cross_dir",
            "dl_x_align_count", "dl_x_align_seq", "dl_x_wait_log_at",
            "dl_grab_fail_since", "dl_grab_start_y",
            "dl_climb_latched", "dl_climb_off_since", "dl_on_rope",
            "dl_climb_confirm", "dl_climb_last_seq",
            "dl_tp_target", "dl_active_rope", "dl_tp_blocked",
            "dl_drop_no_rope", "dl_drop_target", "dl_drop_used", "dl_drop_chain",
            "dl_drop_shift_until", "dl_drop_shift_dir",
            "dl_rope_still_since", "dl_rope_still_y",
            "dl_drop_from_layer", "dl_leave_rope_until", "dl_blocked_hang_log_at",
            "dl_outer_mid_since", "dl_align_mid_clear", "dl_align_mid_seq",
            "dl_climb_saw_mid", "dl_mid_off_since", "dl_climb_diag_at",
            "dl_climb_seen_x", "dl_dismount_done",
            "dl_far_stall_since", "dl_far_stall_x", "dl_far_stall_y",
            "dl_rope_above_key", "dl_rope_above_since",
            "dl_cx_hist",
            "ml_level", "ml_level_pending", "ml_level_since", "ml_dir",
            "ml_switch_n", "ml_switch_at", "ml_pause_until", "ml_levels_logged",
            "dl_tp_settle_until", "dl_tp_nudge_until",
            "dl_idle_wait_eff", "dl_hesitate_until",
            "dl_layer_stable", "dl_layer_pending_raw",
            "dl_layer_confirm", "dl_layer_last_seq",
            "dl_rope_blocked", "dl_drop_blocked", "dl_move_token",
            "dl_move_first_x", "dl_move_first_at", "dl_no_route_since",
            "dl_no_route_log_at", "dl_rope_stall_recover_n",
            "dl_extra_until", "dl_no_monster_tick_at", "dl_landed_until",
            "dl_no_monster_freeze_since",
            "dl_rm_acc_tick", "dl_rm_acc_window", "dl_rm_acc",
            "dl_grab_dir", "dl_transition_dir",
            "dl_sweet_zone", "dl_sweet_hold_since", "dl_force_brake_at",
            "dl_outside_sweet_since",
            "dl_warned_no_zone"):
        state.pop(key, None)
    state["dl_phase"] = "IDLE"
    state["dl_y_stable_count"] = 0


def _rand_uniform(range_pair):
    """返回 [a, b] 之间的随机浮点数。

    只用于**位置抖动（±px）/ 概率 / 相位**这类本来就该均匀的量；
    任何「时长」都不要用它，改用 _rand_s（右偏对数正态）。
    """
    try:
        a, b = float(range_pair[0]), float(range_pair[1])
        return random.uniform(min(a, b), max(a, b))
    except (TypeError, IndexError, ValueError):
        return 0.5


def main():
    _scr_api = globals().get("screen")
    if _scr_api is not None:
        try:
            _scr_info = _scr_api.info()
            if _scr_info.get("mode") == "window":
                _hint = (f"抓屏源=窗口（被遮挡也能抓）：{_scr_info.get('title', '')} "
                         f"hwnd=0x{int(_scr_info.get('hwnd') or 0):X} "
                         f"客户区={_scr_info.get('client')}")
            else:
                _hint = f"抓屏源=屏幕区域：{_scr_info.get('rect')}"
            if _scr_info.get("error"):
                _hint += f"；当前不可用：{_scr_info['error']}"
            _diag(_hint)
        except Exception as exc:
            log(f"抓屏源信息读取失败（按屏幕区域抓取）：{exc}")
    notify_desc = ("旧版微信提醒(notify_enabled)=开" if CONFIG["notify_enabled"]
                   else "旧版微信提醒(notify_enabled)=关")
    _me_zone0 = _zone_of("me")
    if CONFIG["normal_enable"]:
        log(f"启动：平台挂机（模式={CONFIG['grind_mode']}） 攻击键={ATTACK_KEY.upper()} "
            f"群攻={'开(群体键=' + GROUP_ATTACK_KEY.upper() + ',横向=' + str(GROUP_ATTACK_RANGE) + 'px)' if GROUP_ATTACK_ENABLED else '关(单体)'} "
            f"{REALME}→{MONSTER} 外扩 上{ATTACK_RANGE['up']}/下{ATTACK_RANGE['down']}/"
            f"前方{ATTACK_RANGE['forward']}px {notify_desc}")
        _diag(f"拟人化={'开' if CONFIG['human_enabled'] else '关'}，"
              f"平滑={CONFIG['smooth_frames']}帧，松键迟滞={CONFIG['z_release_frames']}帧（区间内随机），"
              f"按键配置={'key_config.json' if _KEY_CONFIG_PATH else '内置默认值'}")
        _diag(f"{REALME} 丢失兜底={'开' if CONFIG['realme_fallback_enabled'] else '关'}"
              f"（记忆 {CONFIG['realme_memory_ttl_s']:g}s、黄菱形位移阈值 "
              f"{CONFIG['realme_memory_max_me_px']:g}px；菱形反推="
              f"{'开' if CONFIG['realme_diamond_infer'] else '关'}"
              f"（比例{'在线标定' if not (CONFIG.get('realme_diamond_scale') or 0) else format(float(CONFIG['realme_diamond_scale']), 'g')}，"
              f"兜底 {CONFIG['realme_diamond_scale_fallback']:g}px/px）；攻击 conf≥"
              f"{CONFIG['realme_attack_min_conf']:.2f}；滞回 进入"
              f"{CONFIG['realme_switch_enter_frames']}帧/恢复"
              f"{CONFIG['realme_switch_exit_frames']}帧；跨帧续接"
              f"{CONFIG['realme_hold_frames']}帧）")
        _diag(f"{REALME} 空间先验=开（门 ±{_RP_GATE_X:.0f}/±{_RP_GATE_Y:.0f}px，"
              f"启动 {_RP_BOOT_FRAMES} 帧建锚，远处候选连续 "
              f"{_RP_REANCHOR_FRAMES} 帧重锚；不修改配置）")
        _diag("定时按键槽位：" + "；".join(
            f"#{i + 1} {'开' if s['enabled'] else '关'} {s['key']} "
            f"按住{s['hold'] * 1000:.0f}ms±{CONFIG['timed_hold_jitter_pct'] * 100:.0f}%"
            f" 每{s['interval']:g}s"
            for i, s in enumerate(CONFIG["timed_keys"])))
        _diag(
            f"[吃药] 自动吃药={'开' if CONFIG.get('potion_enabled') else '关'}；"
            f"加血键={str(CONFIG.get('heal_key') or '').upper() or '未设置'}"
            f" 血量<{CONFIG.get('hp_potion_pct', 0)}%；"
            f"加蓝键={str(CONFIG.get('mana_key') or '').upper() or '未设置'}"
            f" 蓝量<{CONFIG.get('mp_potion_pct', 0)}%（0=关闭）；"
            f"OCR 状态={_vital_state_path()}（过期 "
            f"{float(CONFIG.get('potion_state_max_age_s', 3.0)):g}s 不按）")
        if _me_zone0 is None:
            log("小地图区域=未绘制 → 平台挂机无法定位角色：请先画这块区域")
    else:
        log("启动：仅 jc（UM 驱动）+ 提醒/录像（normal_enable=False）：不攻击、不移动")
    log(f"jc：UM 驱动（in_minigame && game_type=shapes） "
        f"提醒={'开' if CONFIG['jc_alert_enabled'] else '关'} "
        f"录像={'开' if CONFIG.get('jc_rec_enabled', True) else '关'} "
        f"shapes 结束等待{CONFIG.get('jc_result_esc_delay_s', 4.5)}s后按ESC="
        f"{'开' if CONFIG.get('jc_result_esc_enabled', True) else '关'} "
        f"企业微信={'已配置' if _jc_webhook_info().get('url') else '未配置'}")
    _diag(f"卷轴提醒：{JZ} 出现 → 企业微信「{CONFIG.get('jz_alert_text', '出卷轴了！')}」，"
          f"连续出现只提醒一次，最小间隔 {CONFIG.get('jz_alert_cooldown_s', 30.0):g}s，"
          f"conf≥{CONFIG.get('jz_alert_min_conf', MIN_CONF):.2f}")
    _diag(f"UM 状态文件：{_um_state_path() or '未注入'}；超过 "
          f"{CONFIG['jc_um_max_age_s']:g}s 未更新算断线；shapes 超过 "
          f"{CONFIG['jc_um_shapes_max_s']:g}s 未结束则强制收尾（ESC → 恢复挂机）")
    _diag(f"jc 录像：目录 {CONFIG['jc_rec_dir']}，{CONFIG['jc_rec_fps']:g}fps，"
          f"按完 ESC 收尾，上限 {CONFIG['jc_rec_max_s']:g}s / "
          f"{CONFIG['jc_rec_max_mb']:g}MB")
    _diag("脚本停止通知：webhook="
          f"{'已配置' if _jc_webhook_info().get('url') else '未配置→不会发送'}")
    _diag("分域检测：小地图区域→纯 CV 黄菱形/红圆/橙圆；外层→monster*/realme；"
          "jc 状态→读 um_state.json")
    _check_region_scale()
    state = {"zone": "", "alert_at": {}, "converged": False, "next_try": 0.0,
             "lost_since": {}, "z_held": False, "vert_ok": None,
             "vert_fail": 0, "vert_last_seq": None, "dir_held": None,
             "attack_ok": None, "probe_seq": None, "probe": None,
             "hist": [], "gen": 0, "vote_seq": None, "vote_n": 0,
             "resume_logged": False,
             # realme 来源滞回：状态机 / 连续命中与丢失帧数 / 识别帧去重
             "realme_state": "truth", "realme_hit_run": 0,
             "realme_miss_run": 0, "realme_hyst_seq": None,
             # 平台连续按住：当前方向 / 本帧 seq / 上帧位置与时间 / 卡住时间窗 / 跳后等待
             "plat_dir": None, "plat_seq": None,
             "plat_me": None, "plat_me_at": 0.0,
             "plat_stuck_t0": None, "plat_stuck_dist": 0.0,
             "plat_wait_after_jump": False, "plat_jump_seq": None,
             # 平台巡逻瞬移接近：下次可触发时间 / 待验证的瞬移 / 失败退避 / g 是否按住
             "patrol_tp_next_at": 0.0, "patrol_tp_pending": None,
             "patrol_tp_block_until": 0.0, "patrol_tp_last_seq": None,
             "tp_g_held": False,
             # 巡逻目标锁定 / 切换迟滞 / 补跳放弃黑名单 / 补跳收益统计
             "patrol_lock": None, "patrol_new": None, "patrol_skip": [],
             "patrol_frame_key": None, "patrol_move_jump_next": 0.0,
             "jump_state": {},
             "mm_seq_seen": None, "mm_seq_at": 0.0,
             # 新增：锚点锁定 / 可疑帧 / 按 Z 确认 / 速度估计 / 停滞看门狗
             "anchor_ref": None, "suspect_n": 0,
             "ready_n": 0, "ready_seq": None,
             "speed_est": None,
             "last_seq": None, "last_seq_at": 0.0, "stale_logged": False,
             # jc 完全由 UnifiedMonitor 驱动：shapes 回合 + 抑制 + ESC/录像
             "um_jc_active": False, "um_jc_started_at": 0.0,
             "um_jc_round_key": None, "um_jc_alert_key": None,
             "um_jc_esc_key": None, "um_jc_timed_out": False,
             "um_jc_force_hold": False, "um_jc_force_key": None,
             "um_jc_end_at": 0.0, "um_jc_last_log": 0.0,
             "um_jc_offline_at": None,
             "jc_suppress": False,
             # UM 鼠标跟随：已处理的最新 seq / 点击 id / 本局预热 / 时延统计
             "um_mouse_seq": None, "um_mouse_click_id": 0,
             "um_mouse_round": None, "um_mouse_err_at": 0.0,
             "um_mouse_lat_n": 0, "um_mouse_lat_sum": 0.0,
             "um_mouse_lat_max": 0.0, "um_mouse_lat_log_at": 0.0,
             # jc 录像：本段开录时间 / 是否已请求收尾（ESC / UM 断线 / 超时）
             "jc_rec_started_at": 0.0, "jc_rec_stopped": False,
             # me 位置区域过滤：本帧被过滤掉的 me 个数、是否已就该状态打过日志
             "me_zone_active": False, "me_zone_missing": False,
             "me_zone_dropped": 0, "me_zone_logged": False,
             # 卷轴提醒：连续出现去重 + 最小提醒间隔
             "jz_active": False, "jz_absent": 0, "jz_last_alert": 0.0,
             # 长时间离开挂机区域提醒：离开起始时间 / 本段是否已提醒 / 回到区内起始时间
             "away_since": None, "away_alerted": False, "away_inside_since": None,
             # 停手看门狗：上次按攻击键 / 上次拿到有效识别 / 本段是否已提醒
             "last_attack_at": None, "last_snap_ok_at": None,
             "attack_stall_alerted": False}
    # 定时槽位整组关闭时，poll() 立即返回，行为和以前完全一致
    timed = _TimedKeys(CONFIG["timed_keys"], ATTACK_KEY)
    reconnect = None
    reconnect_live = {"snap": None, "mm": None}
    if CONFIG.get("reconnect_enabled"):
        try:
            from reconnect_fsm import ReconnectController

            def _reconnect_map_ready():
                snap = reconnect_live.get("snap")
                mm = reconnect_live.get("mm")
                if snap is None or mm is None or getattr(mm, "me", None) is None:
                    return False
                return any(
                    str(getattr(d, "name", "") or "").lower().startswith(REALME)
                    and float(getattr(d, "conf", 0.0) or 0.0) >= MIN_CONF
                    for d in (getattr(snap, "detections", None) or ()))

            template_dir = str(CONFIG.get("reconnect_template_dir") or "").strip()
            if not template_dir:
                base = (os.path.dirname(_KEY_CONFIG_PATH) if _KEY_CONFIG_PATH
                        else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                template_dir = os.path.join(base, "reconnect_templates")
            grabber = getattr(_scr_api, "grab_recognized", None) if _scr_api else None

            def _reconnect_frame_origin():
                info = _scr_api.info() if _scr_api else {}
                client = info.get("client")
                roi = _scr_api.recognized_rect() if _scr_api else None
                if info.get("mode") == "window" and client and roi:
                    return int(roi[0]) - int(client[0]), int(roi[1]) - int(client[1])
                return (0, 0)

            def _reconnect_release(reason):
                _release_inputs(state, reason)
                motion = globals().get("_FULLMAP_MOTION")
                driver = getattr(motion, "driver", None)
                if driver is not None and hasattr(driver, "_held"):
                    driver._held = None

            reconnect = ReconnectController(
                CONFIG, kb, ms, grabber or (lambda: None),
                _reconnect_release, log,
                map_ready=_reconnect_map_ready, frame_origin=_reconnect_frame_origin,
                sleep_fn=sleep)
        except Exception as exc:
            log(f"[重连] 初始化失败，本次不自动重连：{type(exc).__name__}: {exc}")
    try:
        while True:
            # 优雅停止：F12 / 停止按钮后置位，尽快跳出主循环，让 finally 释放键鼠并关 COM4
            _api = globals().get("api")
            if _api is not None and _api.stop_requested():
                raise SystemExit(0)
            # H7: 人工抢权（F10 暂停切换）同步到 combat_external_hold，立即让出控制权并松键清锁
            _ext_hold = bool(_api is not None and hasattr(_api, "is_paused")
                             and _api.is_paused())
            state["combat_external_hold"] = _ext_hold
            if _ext_hold:
                timed.release_due(state, force=True)
                _release_inputs(state, "F10 人工抢权暂停")
                _hard_release_move_keys(state, "F10 人工抢权暂停")
                _reset_transient_combat_and_motion_state(state)
                if "_patrol_clear_lock" in globals():
                    try:
                        _patrol_clear_lock(state)
                    except Exception:
                        pass
                _poll_sleep()
                continue
            # S1: 物理串口正在自动重连/链路暂不可用时暂停挂机并同步清空软件侧按键持有态，
            # 防止重连成功后底层下发全零帧而软件状态仍误以为键按着。
            if _api is not None and hasattr(_api, "link_ok") and not _api.link_ok():
                _now_lk = time.monotonic()
                if _now_lk - float(state.get("_serial_link_warn_at") or 0.0) >= 3.0:
                    state["_serial_link_warn_at"] = _now_lk
                    log("⚠️ [串口] 物理输出链路重连中/暂不可用，暂停挂机并清空按键状态")
                try:
                    timed.release_due(state, force=True)
                except BaseException:
                    pass
                try:
                    _release_inputs(state, "物理串口重连中暂停")
                    _hard_release_move_keys(state, "物理串口重连中暂停")
                except BaseException:
                    pass
                _poll_sleep()
                continue
            # jc 完全由 UnifiedMonitor 驱动：先判测谎状态，测谎期间不抓快照、不做识别
            _um_jc_tick(state)
            # UM 鼠标目标：只取最新一帧，脚本自己用物理输出发送（桥接不发串口）
            _um_mouse_tick(state)
            # 拟人化延迟松手：目标消失/出范围后晚一点再抬攻击键
            _tick_z_release(state)
            # 定时键到点松手：放在循环最顶部，任何分支 continue 都不会漏抬
            timed.release_due(state)

            # UM 测谎中（jc_suppress）：识别与挂机全部暂停，只转发上面的 UM 鼠标数据。
            # 不抓快照、不做卷轴提醒、不跑休息点/攻击/移动/瞬移；
            # shapes 结束按完 ESC 后抑制解除，下一帧自动恢复识别与挂机。
            if state.get("jc_suppress"):
                timed.release_due(state, force=True)
                _release_inputs(state, "UM 测谎中，识别与挂机暂停")
                _reset_jump_state(state, "UM 测谎中")
                # 测谎小游戏不是挂机场景，跨场景不累计离区时长
                state["away_since"] = None
                state["away_alerted"] = False
                state["away_inside_since"] = None
                # 看门狗：测谎一直不结束时也能在 1 分钟后报“卡在测谎抑制”
                _attack_stall_tick(state, None, None, state.get("active_mode"))
                _poll_sleep()
                continue

            snap = _snapshot()
            mm = _minimap_snapshot()
            _now_cap = time.monotonic()
            state["_latest_snap_mono"] = (
                (_now_cap - max(0.0, float(getattr(snap, "age_ms", 0.0) or 0.0)) / 1000.0)
                if snap is not None else None
            )
            _mm_mono = getattr(mm, "mono_ts", None) if mm is not None else None
            state["_latest_mm_mono"] = (
                float(_mm_mono) if _mm_mono is not None else (
                    (_now_cap - max(0.0, float(getattr(mm, "age_ms", 0.0) or 0.0)) / 1000.0)
                    if mm is not None else None
                )
            )
            reconnect_live["snap"] = snap
            reconnect_live["mm"] = mm
            if reconnect is not None and reconnect.tick():
                timed.release_due(state, force=True)
                _release_inputs(state, "断线重连接管：停止战斗/巡路")
                _reset_jump_state(state, "断线重连接管")
                _reset_transient_combat_and_motion_state(state)
                state["away_since"] = None
                state["away_alerted"] = False
                state["away_inside_since"] = None
                _poll_sleep()
                continue
            # 卷轴提醒：外层 YOLO 的 jz* → 企业微信（连续出现只提醒一次）
            _jz_alert_scan(snap, state)

            # normal_enable=False 时只保留上面的 jc / 提醒 / 录像：
            # 首次切到关闭时立即释放全部按键并清空瞬态，避免热重载关闭后卡键。
            if not CONFIG["normal_enable"]:
                if not state.get("_normal_disabled_released"):
                    state["_normal_disabled_released"] = True
                    timed.release_due(state, force=True)
                    _release_inputs(state, "挂机总开关关闭")
                    _reset_transient_combat_and_motion_state(state)
                    try:
                        kb.release_all_keys()
                    except Exception:
                        pass
                # 挂机整体关闭时不累计离区时长
                state["away_since"] = None
                state["away_alerted"] = False
                state["away_inside_since"] = None
                _poll_sleep()
                continue
            state["_normal_disabled_released"] = False

            # 自动吃药：按宿主 OCR 发布的最新血条/蓝条百分比，低于阈值按加血/加蓝键
            _potion_tick(state)

            now = time.monotonic()

            # ---- 新挂机控制器：平台挂机 / 全图巡路（me/T follow-me 已移除） ---- #
            # realme 静止看门狗：小地图上连续 60s 不动 → 停止脚本
            # 全图巡路模式：黄点贴住小地图边缘时，位移被夹住不代表角色静止，
            # 跳过累计（1C 修复，只作用于 patrol，老模式行为不变）。
            if not (str(CONFIG.get("grind_mode") or "platform") == "patrol"
                    and _fullmap_dot_saturated(mm)):
                _realme_still_watchdog(state, mm, now)
            settings = mm.settings if mm is not None else {}
            # 模式以 key_config.json 的 grind_mode 为唯一真相来源；不再读
            # minimap_state.json 的 settings.mode（它只是小地图快照里的副本，
            # 可能滞后于下拉框，导致 UI 显示 platform 而实际跑 dual_layer）。
            mode = str(CONFIG.get("grind_mode") or "platform")

            # 模式或小地图/安全区配置变化时，先释放旧输入并复位双层运行状态。
            # 绳子配置及其几何判定不在本次签名中，保持原有行为。
            previous_mode = state.get("active_mode")
            mode_changed = previous_mode is not None and previous_mode != mode
            config_changed = False
            if mm is not None:
                config_sig = (tuple(mm.zone or ()),
                              repr(settings.get("safe_zones") or []),
                              repr(settings.get("rope_lines") or []),
                              repr(settings.get("teleport_points") or []))
                previous_sig = state.get("dual_config_sig")
                config_changed = (previous_sig is not None and previous_sig != config_sig
                                  and (mode in ("dual_layer", "multi_layer")
                                       or previous_mode in ("dual_layer", "multi_layer")))
                state["dual_config_sig"] = config_sig
            if mode_changed or config_changed:
                reason = (f"挂机模式切换：{previous_mode} → {mode}" if mode_changed
                          else "小地图区域或安全区配置变化")
                _reset_dual_layer_runtime(state, reason)
                # 模式/区域变了，离区计时按新判据重新开始
                state["away_since"] = None
                state["away_alerted"] = False
                state["away_inside_since"] = None
            state["active_mode"] = mode
            # 小地图帧率需求：爬绳/切层 30Hz、走位 15Hz、站桩 10Hz、jc 2Hz
            _publish_minimap_demand(state, _minimap_demand_hz(state, mode))
            # 停手看门狗：超过阈值没攻击就日志 + 企业微信提醒（只提醒，不恢复）
            # 全图巡路阶段1 不攻击，跳过提醒避免误报。
            if mode != "patrol":
                _attack_stall_tick(state, snap, mm, mode)

            # === 全局安全区门控（仅双层挂机启用）===
            # 安全区是双层挂机的专属配置；平台挂机/巡逻/全图巡路若也套用，
            # 平台中心不在安全区里时会被一直判「越界」拉走，表现为平台巡逻出圈。
            safe_zones = settings.get("safe_zones") if isinstance(settings, dict) else None
            if mode not in ("dual_layer", "multi_layer"):
                safe_zones = None
                # 从双层挂机切过来时，解除残留的安全区拉回状态，避免方向键卡住
                if state.get("safety_returning"):
                    _release_inputs(state, "非双层挂机模式，解除安全区拉回")
                    state["safety_returning"] = False
                    state["safety_pull_dir"] = None
                    state["safety_sync_at"] = None
                state["safety_pull_until"] = 0.0
                state["safety_pull_block_dir"] = None
            # 启动诊断：第一帧打印 safe_zones 状态（只打一次）
            if not state.get("safety_logged"):
                state["safety_logged"] = True
                if safe_zones:
                    log(f"[安全区] 门控已启用：收到 {len(safe_zones)} 个安全区（mode={mode}），每帧检查黄菱形 X")
                elif mode not in ("dual_layer", "multi_layer"):
                    log(f"[安全区] 门控未启用：安全区仅双层/多层挂机生效（mode={mode}），不限制黄菱形位置")
                else:
                    log(f"[安全区] 门控未启用：safe_zones 为空或未传入（mode={mode}），不限制黄菱形位置")
            # 双层挂机：角色在绳子上时 X 由绳子决定，暂停安全区 X 门控
            # （否则一越界就松掉 up 键，角色直接从绳子上掉下去）
            _on_rope_now = False
            if mode in ("dual_layer", "multi_layer") and mm is not None and mm.me is not None:
                try:
                    _mh = float(mm.me.get("h") or 6.0)
                    _mcx = float(mm.me.get("cx"))
                    _mcy = float(mm.me.get("cy"))
                    for _r in _dl_rope_list(settings):
                        _m = _dl_rope_metrics(_r)
                        if _m is None:
                            continue
                        # 在绳子上 = Y 有重叠 + X 对齐任意一根绳子
                        if ((_mcy + _mh / 2.0 >= _m["top"])
                                and (_mcy - _mh / 2.0 <= _m["bot"])
                                and abs(_mcx - _m["x"]) <= 4.0):
                            _on_rope_now = True
                            break
                except (KeyError, TypeError, ValueError):
                    _on_rope_now = False
            # 长时间离开挂机区域（容错圈 / 安全区）→ 企业微信提醒一次，回区后重新计时
            # 全图巡路阶段1 没有平台中心/安全区概念，跳过该提醒。
            if mode != "patrol":
                _away_alert_tick(state, mm, settings, mode, now, _on_rope_now)
            # 真在爬绳 / 抓绳锁存 / 几何上压在绳上，都跳过安全区 X 门控：
            # 绳上左右键无效，硬按会被卡在绳顶或绳底。几何判定已收紧到 ±4px。
            _rope_exempt = (bool(state.get("dl_on_rope"))
                            or bool(state.get("dl_climb_latched"))
                            or _on_rope_now)
            if safe_zones and mm is not None and mm.me is not None and not _rope_exempt:
                try:
                    me_cx = float(mm.me.get("cx"))
                    me_cy = float(mm.me.get("cy"))
                    # 每 2 秒打一次位置诊断（不管越界没）
                    if not state.get("safety_diag_last") or (now - state["safety_diag_last"]) >= 2.0:
                        state["safety_diag_last"] = now
                        # 计算最近安全区的 X 范围
                        zones_info = []
                        for z in safe_zones:
                            try:
                                zx, zw = float(z.get("x", 0)), float(z.get("w", 0))
                                zones_info.append(f"[{zx:.0f}-{zx+zw:.0f}]")
                            except Exception:
                                pass
                        _zmin, _zmax = _safe_zone_x_range(safe_zones, me_cy)
                        contains = (_zmin is not None and _zmax is not None
                                    and _zmin <= me_cx <= _zmax)
                        log(f"[安全区] 诊断：me_cx={me_cx:.1f} me_cy={me_cy:.1f} 安全区X范围="
                            f"{' '.join(zones_info)} padding=0 包含={'是' if contains else '否'}")
                    # 按当前层的 Y 取该层安全区的 X 范围：两层地图边界不同，
                    # 取并集会让下层按上层的更宽边界多走一段、甚至走出边沿。
                    min_left, max_right = _safe_zone_x_range(safe_zones, me_cy)
                    contains = (min_left is not None and max_right is not None
                                and min_left <= me_cx <= max_right)
                    # 提前预防：还在区内、但离某条边界不足 margin px 时，也主动往内走。
                    # 只等“走出去再回”来不及——从右边沿走出去会直接掉下平台，
                    # 掉下去以后按方向键也回不来（日志实测 x=83.7/me_cy=57.5 冻结 2 小时）。
                    edge_margin = float(CONFIG.get("safe_zone_edge_margin_px", 0.0))
                    # 需要提前预防时可把 safe_zone_idle_edge_margin_px 调大：
                    # 待机时角色可能被外部输入带着持续往右漂（6px/s），留余量能提前按回来。
                    if state.get("dl_no_monster_since") is not None:
                        edge_margin = max(
                            edge_margin,
                            float(CONFIG.get("safe_zone_idle_edge_margin_px", 0.0)))
                    hysteresis = float(CONFIG.get("safe_zone_edge_hysteresis_px", 0.0))
                    direction = None
                    edge_dist = None
                    if contains:
                        edge_dir = None
                        if min_left is not None and max_right is not None:
                            d_left = me_cx - min_left
                            d_right = max_right - me_cx
                            if d_right < d_left:
                                edge_dir, edge_dist = "left", d_right
                            else:
                                edge_dir, edge_dist = "right", d_left
                        # 迟滞：进入看 margin，退出要退到 margin+4 以外，
                        # 避免在阈值上抖动时“按一下→松手→又漂出去”。
                        latch = bool(state.get("safety_edge_latch"))
                        if edge_dir is not None and edge_dist is not None:
                            if not latch and edge_margin > 0 and edge_dist < edge_margin:
                                latch = True
                            elif latch and edge_dist > edge_margin + hysteresis:
                                latch = False
                            if latch:
                                direction = edge_dir
                        state["safety_edge_latch"] = latch
                    elif min_left is not None and max_right is not None:
                        if me_cx < min_left:
                            direction, edge_dist = "right", min_left - me_cx
                        else:
                            direction, edge_dist = "left", me_cx - max_right
                    # 回区看门狗：8s 内距边界没有缩小，说明走不回去
                    # （被地形卡住 / 掉到另一层），不能无限冻结一切操作。
                    if (direction is not None
                            and now >= float(state.get("safety_giveup_until") or 0.0)):
                        _best = state.get("safety_best_edge")
                        if (_best is None
                                or float(edge_dist or 0.0) < float(_best) - 0.5):
                            state["safety_best_edge"] = float(edge_dist or 0.0)
                            state["safety_stall_since"] = now
                        elif now - float(state.get("safety_stall_since") or now) >= 8.0:
                            log(f"[安全区] 8s 内无法回到安全区（x={me_cx:.1f}，"
                                f"距边界 {float(edge_dist or 0.0):.1f}px），"
                                "放弃拉回，交回挂机逻辑")
                            state["safety_returning"] = False
                            state["safety_giveup_until"] = now + 5.0
                            state["safety_best_edge"] = None
                            state["safety_stall_since"] = None
                            state["safety_edge_latch"] = False
                            state["safety_hold_since"] = None
                            _hard_release_move_keys(state, "安全区返回 8s 无进展")
                            direction = None
                    if direction is not None:
                        # 越界 / 贴近边界：停止一切操作（攻击/跳跃/瞬移/寻怪/切层全停），
                        # 只按住朝安全区的方向走，按右偏随机间隔重新同步一次按键
                        # （中位约 0.7s；防串口空闲 10s 自动 release_all 把键放掉后不再发），
                        # 一直走到回到安全区为止。不做任何多余判断。
                        if (not state.get("safety_returning")
                                or state.get("safety_pull_dir") != direction):
                            _prev_pull = state.get("safety_pull_dir")
                            state["safety_pull_dir"] = direction
                            state["safety_returning"] = True
                            state["safety_sync_at"] = 0.0
                            state["safety_sync_gap_s"] = None
                            state["safety_hold_since"] = now
                            state["safety_best_edge"] = None
                            state["safety_stall_since"] = now
                            log(f"[安全区] {'越界' if not contains else '贴近边界'}（mode={mode}, "
                                f"x={me_cx:.1f}，距边界 {float(edge_dist or 0.0):.1f}px），"
                                f"停止其它操作，按 {direction} 走回")
                            # 首次触发 / 换向：先走统一的转身过渡（惯性→收脚→枢轴），
                            # 再按返回方向；惯性期间旧方向仍按着，收脚时才物理松键。
                            # 同向的周期性重按保持原样，不做停顿。
                            if CONFIG.get("human_enabled"):
                                _human_turn_transition(
                                    state, direction, old_key=_prev_pull or "",
                                    release=lambda: _hard_release_move_keys(
                                        state, "安全区返回：转身过渡"))
                                state["safety_sync_at"] = 0.0
                        sync_gap_s = float(state.get("safety_sync_gap_s")
                                           or _safety_sync_gap_s())
                        if now - float(state.get("safety_sync_at") or 0.0) >= sync_gap_s:
                            _hard_release_move_keys(state, "安全区返回：停止其它操作")
                            try:
                                kb.down(direction)
                            except Exception as exc:
                                log(f"[安全区] 按 {direction} 失败（忽略）：{exc}")
                            state["dir_held"] = direction
                            state["plat_dir"] = direction
                            state["safety_sync_at"] = now
                            state["safety_sync_gap_s"] = _safety_sync_gap_s()
                        # 回区路上遇到怪也打：只按攻击键，不改方向、不追、不跳。
                        # （方向键优先保证回区，攻击键与方向键互不冲突）
                        try:
                            if snap is not None:
                                _rh, _rw, _rmb, _rrb, _rd = _attack_probe(
                                    snap, state, mm, False)
                                if _rh:
                                    _attack_key_hold(state)
                                else:
                                    _z_release(state, "安全区返回途中：范围内无怪")
                        except Exception as exc:
                            log(f"[安全区] 返回途中攻击失败（忽略）：{exc}")
                        state["safety_pull_until"] = now + 1.0
                        # 拉回后只冻结“朝触发边界那一侧”的寻怪走位，反方向照常追
                        state["safety_pull_block_dir"] = (
                            "right" if direction == "left" else "left")
                        _poll_sleep()
                        continue
                    # 明确看到在安全区内（且没贴近边界）→ 释放返回键。
                    # 注意：必须放在“mm.me 可用”这个分支里——小地图丢帧时不能松开
                    # 返回键，否则频繁丢帧会把返回动作反复打断（以前会误报“回到安全区”）。
                    if state.get("safety_returning"):
                        _release_inputs(state, "安全区门控：已回到安全区")
                        # 门控期间挂机状态机没有运行：把各计时器整体后移门控时长，
                        # 否则回区瞬间会误判“无怪超时/走位超时”。
                        _gate_dur = max(0.0, now - float(
                            state.get("safety_hold_since") or now))
                        if _gate_dur > 0.0:
                            for _tk in ("dl_phase_enter_at", "dl_no_monster_since"):
                                _tv = state.get(_tk)
                                if _tv is not None:
                                    try:
                                        state[_tk] = float(_tv) + _gate_dur
                                    except (TypeError, ValueError):
                                        pass
                            _dt = state.get("dl_drop_target")
                            if isinstance(_dt, dict) and _dt.get("at") is not None:
                                try:
                                    _dt["at"] = float(_dt["at"]) + _gate_dur
                                except (TypeError, ValueError):
                                    pass
                        state["safety_returning"] = False
                        state["safety_hold_since"] = None
                        state["safety_best_edge"] = None
                        state["safety_stall_since"] = None
                        state["safety_pull_dir"] = None
                        log("[安全区] 已回到安全区，已松开方向键")
                        state["safety_returning"] = False
                        state["safety_sync_at"] = None
                        state["safety_sync_gap_s"] = None
                        state["safety_edge_latch"] = False
                except (TypeError, ValueError):
                    pass

            # 休息点状态机：启用且处于「前往/休息中」时接管本帧；
            # 关闭或仍处挂机阶段返回 False，完全走下面的原有分支。
            # 全图巡路阶段1 不接管（休息点会按键，阶段1 禁止）。
            if mode != "patrol" and _rest_tick(state, snap, mm, settings):
                timed.poll(state["z_held"], state.get("jc_suppress", False),
                           state.get("atk_key_held"), state=state)
                _poll_sleep()
                continue
            if mode != "patrol":
                # 切出全图巡路：先松掉标定步按住的方向键
                _fullmap_walk_abort(state, "已切出全图巡路")
                # 下次切回巡路时首帧再兜底释放一次输入（见 _patrol_tick 开头）
                state["patrol_inputs_cleared"] = False
            _human_stats_tick(time.monotonic())   # 拟人化：首帧摘要 + 每 30s 统计
            if mode == "patrol":
                # 全图巡路：巡路 tick 之后也跑定时按键槽位（原来这里直接 continue，
                # 界面「定时按键」在 patrol 下永远不会触发；冲突保护沿用 poll：
                # 与按住中的攻击键 / jc 抑制 / 方向键冲突时自动跳过本次）
                _patrol_tick(state, snap, mm, settings)
                timed.poll(state["z_held"], state.get("jc_suppress", False),
                           state.get("atk_key_held"), state=state)
                _poll_sleep()
                continue
            if mode == "platform_patrol":
                _platform_patrol_tick(state, snap, mm, settings)
            elif mode in ("dual_layer", "multi_layer"):
                _dual_layer_tick(state, snap, mm, settings, mode)
            else:
                _platform_tick(state, snap, mm, settings)
            timed.poll(state["z_held"], state.get("jc_suppress", False),
                       state.get("atk_key_held"),
                       direction_keys=state.get("dl_dirs"), state=state)
            _poll_sleep()
            continue

    finally:
        # 正常退出/异常退出统一兜底：Z 与可能还按着的方向键都要抬起；
        # H2/B1: 串口已断线时释放可能再抛 PhysicalOutputLost，不能打断收尾和外层告警
        try:
            _release_inputs(state, "脚本退出")
        except BaseException:
            pass
        try:
            kb.release_all_keys()
        except BaseException:
            pass


# ==== 入口 ====
_PhysicalOutputLost = globals().get("PhysicalOutputLost")
try:
    main()
except BaseException as _exc:
    if _PhysicalOutputLost is not None and isinstance(_exc, _PhysicalOutputLost):
        log(f"⛔ 物理串口输出中断，已立即停机（禁止回退本机 SendInput）：{_exc}")
        _notify_script_stopped(f"物理输出中断：{_exc}")
        raise
    if isinstance(_exc, Exception):
        log("脚本异常终止：\n" + traceback.format_exc())
        _notify_script_stopped("未捕获异常终止")
    else:
        raise
