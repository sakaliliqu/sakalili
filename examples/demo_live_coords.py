"""示例：实时读取检测坐标（每帧最新结果 + 按类别取全部目标）。

运行方式：程序里点「加载脚本」选中本文件 → 勾选风险确认 → 点「运行」。
前提：已框选识别区域，且「自动识别（实时）」（默认勾选）在跑；
      程序每完成一次识别就把结果写给脚本，这里读到的永远是最后一帧。

三套坐标，别混用：
    xyxy / center          画面内坐标，原点 = 识别区域左上角
    screen_xyxy / screen_center  屏幕绝对坐标，可直接喂给 ms.move_to / ms.click
    region / region_size   子区域信息与画面尺寸，用于算相对位置（rel_center 是 0~1）

检测帧与子区域是两条独立通道，时间戳可能不同步。做动作前先记下
region 的 version，读完检测结果再核对 version 没变，才说明"框 + 帧"是同一布局。
"""

import time

TARGET = "me"        # 想找的类别名；内置 COCO 模型没有 "me" 时不会报错，只是空列表
MIN_CONF = 0.35
MAX_AGE_MS = 500     # 超过这个年龄的结果视为过期，不拿它做动作
DURATION = 20.0      # 演示时长（秒）
POLL = 0.15          # 轮询间隔（秒）

log("实时坐标演示开始：每出现新一帧打印一次（F12 急停）")
log("说明：xyxy/center 是画面内坐标；screen_* 是屏幕绝对坐标")

last_seq = None
shown = 0
end_at = time.monotonic() + DURATION
while time.monotonic() < end_at:
    # 1) 先记版本；读完检测结果后核对，避免把两次不同布局拼在一起
    state = region.state()
    version = state["version"]

    t0 = time.perf_counter()
    snap = detect.latest(max_age_ms=MAX_AGE_MS)
    read_ms = (time.perf_counter() - t0) * 1000.0

    if region.state()["version"] != version:
        log("读取期间子区域发生了变化，丢弃这一帧（下一轮再读）")
        sleep(POLL)
        continue
    if snap is None:
        log("没有可用的识别结果：确认「自动识别（实时）」已勾选、区域未被清除")
        sleep(POLL)
        continue
    if snap.seq == last_seq:
        # 还没有新帧，别把旧帧当新结果反复打印
        sleep(POLL)
        continue

    last_seq = snap.seq
    shown += 1
    if not snap.detections:
        # 无目标时是明确的空结果 + 新的 seq/ts，不会沿用上一帧
        log(f"帧 {snap.seq} age={snap.age_ms:.0f}ms：未检测到目标（读取 {read_ms:.2f}ms）")
    else:
        log(f"帧 {snap.seq} age={snap.age_ms:.0f}ms：{len(snap.detections)} 个目标"
            f" 区域={snap.region} 画面={snap.image_size} 读取 {read_ms:.2f}ms")
        for d in snap.detections[:5]:
            log(f"  {d.name}#{d.cls_id} conf={d.conf:.2f}"
                f" 画面中心=({d.cx:.0f},{d.cy:.0f})"
                f" 屏幕中心=({d.screen_center[0]:.0f},{d.screen_center[1]:.0f})"
                f" screen_valid={d.screen_valid} rel={d.rel_center}")

    # 2) 一次拿到某类别的全部目标（不用只取一个最优结果）
    hits = detect.all(TARGET, min_conf=MIN_CONF, max_age_ms=MAX_AGE_MS)
    if hits:
        log(f"  类别 {TARGET} 共 {len(hits)} 个：")
        for d in hits:
            log(f"    screen_xyxy={tuple(round(v) for v in d.screen_xyxy)}"
                f" 中心={tuple(round(v) for v in d.screen_center)} conf={d.conf:.2f}")

    # 3) 子区域坐标（和检测帧可能不是同一时刻，动作前用上面的 version 校验）
    if state["ok"]:
        info = state["info"]
        log(f"  子区域 屏幕=({info.x},{info.y},{info.w},{info.h})"
            f" local=({info.local_x},{info.local_y}) version={info.version}")
    else:
        log(f"  子区域不可用：state={state['state']}（{state['message']}）")

    sleep(POLL)

log(f"演示结束，共打印 {shown} 帧。读取开销：单次 latest() 约 0.0x ms（内存快照，不抓屏）")
