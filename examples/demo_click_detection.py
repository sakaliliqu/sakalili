"""示例：识别到指定类别后，把鼠标移到它的中心点并单击。

坐标说明（重要）：
  * detect 返回的 xyxy / center 是「画面内坐标」：原点 = 识别区域左上角，
    与抓取到的图像像素 1:1 对齐，适合做裁剪、画框、按区域内的相对位置判断；
  * screen_xyxy / screen_center 是「屏幕绝对坐标」：区域左上角 + 画面坐标，
    适合直接喂给 ms.move_to / ms.click，去点真实屏幕上的那个位置；
  * 结果没有屏幕偏移（比如缺少 region）时，screen_center 会退回画面坐标，
    screen_valid 为 False。点之前先判断，避免点到错误位置。

使用前提：
  1. 程序里已框选屏幕区域（或接入窗口抓取），并且正在识别：
     框选后勾选「自动识别」，或先点一次「识别当前画面」；
  2. 画面里确实有 TARGET 这一类目标（默认 cup，可按需改）。
"""

TARGET = "cup"        # 改成你要找的类别名（也可写类别 id，如 41）
MIN_CONF = 0.35
TIMEOUT = 10.0

log(f"等待目标 {TARGET}（最多 {TIMEOUT}s）…")
det = detect.wait_for(TARGET, min_conf=MIN_CONF, timeout=TIMEOUT)

if det is None:
    log(f"超时：{TIMEOUT}s 内没有出现 {TARGET}。"
        "请确认已开启识别、画面中有该目标、置信度阈值不要太高。")
else:
    log(f"命中 {det.name}(id={det.cls_id}) conf={det.conf:.3f} "
        f"帧号={det.seq} 结果延迟={det.age_ms:.0f}ms")
    log(f"画面坐标: bbox=({det.x1:.0f},{det.y1:.0f})-({det.x2:.0f},{det.y2:.0f}) "
        f"中心=({det.cx:.0f},{det.cy:.0f})")
    log(f"屏幕坐标: bbox=({det.screen_xyxy[0]:.0f},{det.screen_xyxy[1]:.0f})-"
        f"({det.screen_xyxy[2]:.0f},{det.screen_xyxy[3]:.0f}) "
        f"中心=({det.screen_center[0]:.0f},{det.screen_center[1]:.0f})")

    x, y = det.screen_center
    if det.screen_valid:
        log("使用屏幕绝对坐标移动并单击")
        ms.move_to(int(x), int(y))
        sleep(0.15)
        ms.click()
        log(f"已单击 ({int(x)}, {int(y)})")
    else:
        log("检测结果没有屏幕偏移：只打印坐标，不做真实点击")

    snap = detect.latest(max_age_ms=1000)
    if snap is not None:
        log(f"最新快照 seq={snap.seq} 延迟={snap.age_ms:.0f}ms "
            f"本帧共 {len(snap.detections)} 个目标")
