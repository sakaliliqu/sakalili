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
