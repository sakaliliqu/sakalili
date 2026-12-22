"""测速探针：实测「按住方向键 1 秒，目标在屏幕上移动多少像素」。

用途
----
给 demo_follow_me.py 里的 CONFIG["speed_px_per_sec"]（px/s）找一个本机、本游戏的实际值，
避免凭感觉填一个导致走过头或走不到的系数。

用法
----
1. 先在程序里框选识别区域，让目标（默认类别 me）稳定出现在画面里；
2. 在「5 · 键鼠自动化脚本」里加载本文件，勾选风险确认，点「运行」；
3. 脚本会自己按住 → 松开方向键做几组测量，最后打印一行可直接照抄的结论。
   F12 / 「停止」随时可以中断（主程序会按系统真实按键状态补发释放）。

精度说明（判断结果能不能用的依据）
----------------------------------
- 这个速度是「屏幕像素/秒」，会受游戏惯性、加速、镜头跟随、目标远近、
  帧率与输入延迟影响，只是**当前场景下的粗略值**；
- 脚本用「中位数」抵消单次抖动；如果各次样本离散度大（打印里会标），
  说明场景不稳定，建议增大 SAMPLES_PER_DIR 或换到空旷、无遮挡处重测；
- 左右差异通常来自视角/按键手感不对称，属于正常现象，取两者平均更稳；
- demo_follow_me.py 里建议先填本值，再按实际跟随效果微调 ±10%~20%。

首次真机运行注意
----------------
- 目标尽量从子区域/识别区域**中间**开始，左右各留出至少 1.5 秒的行程；
  太靠边时脚本会主动跳过该次测量并提示（否则位移会被边界截断，结果偏小）；
- 测量期间不要手动碰键鼠，也不要让目标被遮挡；
- 关闭冲刺/加速类技能，保持镜头视角不变；
- 脚本只按左右方向键，不会点击鼠标；异常退出也会在 finally 里释放所有方向键。
"""

# ============================ 参数（改这里） ============================ #
TARGET = "me"              # 目标类别名（内置模型里没有 me 时，先训练自定义模型）
MIN_CONF = 0.35            # 置信度阈值
HOLD_SECONDS = 1.0         # 每次按住方向键的时长
SETTLE_SECONDS = 0.3       # 松手后等待画面稳定/识别刷新
SAMPLES_PER_DIR = 3        # 每个方向测几次（取中位数）
DIRECTIONS = ("right", "left")   # 方向顺序
MAX_AGE_MS = 600           # 只认这么新的识别结果
EDGE_MARGIN_PX = 60        # 距区域边缘小于该值就跳过（防止走出画面）
PREFLIGHT_TRIES = 25       # 测量前确认目标稳定出现的尝试次数（每次 0.1s）
FRAME_TIMEOUT_TRIES = 60   # 等新一帧的尝试次数（每次 0.03s，约 1.8s）
# ====================================================================== #

KEY_NAMES = {"right": "right", "left": "left", "up": "up", "down": "down"}
ALL_KEYS = ("left", "right", "up", "down")


def _median(values):
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return None
    if n % 2:
        return ordered[n // 2]
    return (ordered[n // 2 - 1] + ordered[n // 2]) / 2.0


def _pick(snap, ref=None):
    """从快照里挑一个目标：同类、过阈值、有屏幕坐标；多个时优先离上次位置最近的。"""
    if snap is None:
        return None
    best = None
    best_key = None
    wanted = str(TARGET).lower()
    for det in snap.detections:
        if str(det.name).lower() != wanted:
            continue
        if det.conf < MIN_CONF or not det.screen_valid:
            continue
        if ref is None:
            key = det.conf
        else:
            dx = det.screen_center[0] - ref[0]
            dy = det.screen_center[1] - ref[1]
            key = -(dx * dx + dy * dy)
        if best is None or key > best_key:
            best, best_key = det, key
    return best


def _read(ref=None):
    snap = detect.latest(max_age_ms=MAX_AGE_MS)
    return snap, (_pick(snap, ref) if snap is not None else None)


def _bounds(snap):
    """识别区域的屏幕绝对 (x, y, w, h)：优先问 region，拿不到再用快照自带的。"""
    try:
        info = region.outer()
        return info.x, info.y, info.w, info.h
    except Exception:
        pass
    if snap is not None and snap.region:
        return snap.region
    return None


def _edge_reason(direction, center, snap):
    """目标离前进方向边界太近时返回原因，否则返回空字符串。"""
    box = _bounds(snap)
    if not box:
        return ""
    bx, by, bw, bh = box
    if direction == "right":
        room = (bx + bw) - center[0]
        if room < EDGE_MARGIN_PX:
            return f"目标离右边界只剩 {room:.0f}px，继续走会被画面截断"
    elif direction == "left":
        room = center[0] - bx
        if room < EDGE_MARGIN_PX:
            return f"目标离左边界只剩 {room:.0f}px，继续走会被画面截断"
    return ""


def _wait_newer(seq_before, ref):
    """等到比 seq_before 更新的一帧，并且这一帧里还能找到目标。"""
    for _ in range(FRAME_TIMEOUT_TRIES):
        snap, det = _read(ref)
        if snap is not None and snap.seq > seq_before and det is not None:
            return snap, det
        sleep(0.03)
    return None, None


def _preflight():
    for _ in range(PREFLIGHT_TRIES):
        snap, det = _read()
        if det is not None:
            return snap, det
        sleep(0.1)
    return None, None


def _measure_once(direction, ref, index):
    """测一次：返回 (px/s 或 None, 新参考位置)。"""
    snap0, det0 = _read(ref)
    if det0 is None:
        log(f"[{direction}#{index}] 目标丢失或结果过期，跳过本次")
        sleep(0.2)
        return None, ref

    ref = det0.screen_center
    reason = _edge_reason(direction, ref, snap0)
    if reason:
        log(f"[{direction}#{index}] 跳过：{reason}"
            "（先把目标移到中间再测，否则结果会偏小）")
        return None, ref

    x0 = ref[0]
    seq0 = snap0.seq
    key = KEY_NAMES.get(direction, direction)

    log(f"[{direction}#{index}] 按住 {key} {HOLD_SECONDS:.1f}s …（x={x0:.0f}）")
    kb.down(key)
    try:
        sleep(HOLD_SECONDS)
    finally:
        kb.up(key)          # 无论正常结束还是异常都先松手
    sleep(SETTLE_SECONDS)

    snap1, det1 = _wait_newer(seq0, ref)
    if det1 is None:
        log(f"[{direction}#{index}] 松手后没有拿到更新的识别结果，跳过")
        return None, ref

    ref = det1.screen_center
    dx = ref[0] - x0
    if direction == "right" and dx <= 1:
        log(f"[{direction}#{index}] 位移 {dx:+.0f}px 与方向不符，跳过"
            "（目标被挡住、走不动，或同时出现了另一个同类目标）")
        return None, ref
    if direction == "left" and dx >= -1:
        log(f"[{direction}#{index}] 位移 {dx:+.0f}px 与方向不符，跳过"
            "（目标被挡住、走不动，或同时出现了另一个同类目标）")
        return None, ref

    speed = abs(dx) / HOLD_SECONDS
    log(f"[{direction}#{index}] x {x0:.0f} → {ref[0]:.0f}（Δ={dx:+.0f}px，"
        f"{HOLD_SECONDS:.1f}s）≈ {speed:.0f} px/s")
    return speed, ref


def _report(samples):
    medians = {}
    log("=" * 46)
    log("测速结果")
    for direction in DIRECTIONS:
        values = samples.get(direction) or []
        label = {"right": "右", "left": "左", "up": "上", "down": "下"}.get(direction, direction)
        if not values:
            log(f"[{label}] 没有有效样本（{SAMPLES_PER_DIR} 次全部跳过）")
            continue
        values_txt = ", ".join(f"{v:.0f}" for v in values)
        med = _median(values)
        medians[direction] = med
        spread = (max(values) - min(values)) / med * 100 if med > 0 else 0
        log(f"[{label}] 有效 {len(values)}/{SAMPLES_PER_DIR} 次: {values_txt} px/s "
            f"→ 中位数 {med:.0f}（离散度 {spread:.0f}%）")
        if spread > 30:
            log(f"     ⚠ [{label}] 各次差异较大，结果可能不可靠："
                "换到更空旷的位置、关闭加速后再测，或增加每方向次数。")

    if not medians:
        log("测速失败：没有拿到任何有效样本。")
        log("请确认目标能稳定出现在识别区域中间，且方向键在目标程序里确实能移动。")
        return

    if len(medians) >= 2:
        values = list(medians.values())
        diff = (max(values) - min(values)) / (sum(values) / len(values)) * 100
        log(f"左右中位数差异: {diff:.0f}%")
        if diff > 20:
            log("     ⚠ 左右差异偏大，可能是视角/惯性/按键不对称；"
                "建议取较慢的一侧更稳妥。")
    else:
        log("     ⚠ 只有一侧有有效样本，建议把目标移到中间，左右各测几次再取平均。")

    suggestion = round(sum(medians.values()) / len(medians))
    log("=" * 46)
    log(f"建议 speed_px_per_sec = {suggestion}")
    log("把上面这行填进 demo_follow_me.py 的 CONFIG[\"speed_px_per_sec\"] 即可；"
        "实际跟随时再按效果微调 ±10%~20%。")


def main():
    log("测速探针开始：按住方向键测 px/s（F12 可随时中断）")
    log(f"参数: 类别={TARGET} 阈值={MIN_CONF} 按住={HOLD_SECONDS:.1f}s "
        f"等待={SETTLE_SECONDS:.1f}s 每方向={SAMPLES_PER_DIR}次 顺序={DIRECTIONS}")

    try:
        status = region.state()
        if status.get("ok"):
            info = status["info"]
            log(f"识别区域: 屏幕=({info.x},{info.y},{info.w},{info.h}) 版本={info.version}")
        elif status.get("state") == "no_sub":
            log("提示: 未绘制子区域，但外层识别区域仍可用于测速。")
    except Exception:
        pass

    snap, det = _preflight()
    if det is None:
        log("未检测到目标：请先让目标稳定出现在识别区域里（且自动识别处于开启状态），"
            "再运行本脚本。为避免盲按方向键，本次不执行测量。")
        return

    log(f"已锁定目标 {det.name} conf={det.conf:.2f} 屏幕中心=({det.screen_center[0]:.0f},"
        f"{det.screen_center[1]:.0f})，开始测量…")

    ref = det.screen_center
    samples = {}
    for direction in DIRECTIONS:
        values = []
        for i in range(1, SAMPLES_PER_DIR + 1):
            speed, ref = _measure_once(direction, ref, i)
            if speed is not None:
                values.append(speed)
        samples[direction] = values

    _report(samples)


try:
    main()
except BaseException as exc:
    log(f"测速异常中止: {type(exc).__name__}: {exc}")
    raise
finally:
    # 正常结束/异常退出都补一次释放；F12/停止是进程级终止，
    # 由主程序按系统真实按键状态补发释放，不会留下按住的键。
    try:
        kb.release(*ALL_KEYS)
    except Exception:
        pass
    log("已释放左右方向键。")
