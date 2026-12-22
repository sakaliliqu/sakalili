"""示例 E：读取「子区域」颜色，并据此做一次键鼠动作。

使用前提（都在界面里操作，脚本不负责框选）
------------------------------------------
1. 点「框选屏幕区域」，在屏幕上框出外层识别范围；
2. 在左侧预览图上按住鼠标左键拖出一块**子区域**（拖动内部可移动，拖边角可缩放，
   右键清除）。脚本读的就是这块子区域；
3. 运行本脚本。

坐标体系（务必分清）
--------------------
- 子区域在界面里以**画面内坐标**存储：以「外层区域左上角」为原点、单位是像素，
  即 region.local_x / region.local_y（外层没被缩放时等于抓图的像素下标）。
- region.x / region.y / region.w / region.h 是子区域的**屏幕绝对坐标**，
  可直接交给 ms.move_to / ms.click。
- 抓图数组 img 的下标 (lx, ly) 是子区域内的像素下标，换算：
      screen_x = region.x + lx
      screen_y = region.y + ly
- 抓的是**调用 capture() 那一刻**的屏幕画面（脚本进程自己用 mss 抓），
  与主界面预览是否冻结无关。
- 外层重新框选、子区域被改动时，region.version 会 +1；本脚本每轮都会重新读取，
  所以中途改框不会用旧坐标。
"""

# 目标颜色按 BGR 写（OpenCV 顺序）。纯红 = (0, 0, 255)
TARGET_BGR = (0, 0, 255)
TOLERANCE = 50        # 每个通道允许的偏差
HIT_RATIO = 0.30      # 子区域内目标色占比超过 30% 才动作
MAX_WAIT = 30.0       # 等待子区域的最长秒数

log("等待子区域（请先在预览图上拖出子区域）…")
waited = 0.0
info = None
while waited < MAX_WAIT:
    try:
        info = region.snapshot()
        break
    except Exception as exc:
        if waited == 0:
            log(f"暂时读不到子区域：{exc}")
        sleep(1.0)
        waited += 1.0

if info is None:
    log("超时：没有读到子区域，脚本结束（未做任何点击）。")
else:
    log(
        f"子区域：屏幕 x={info.x}, y={info.y}, 宽={info.w}, 高={info.h}；"
        f"画面内 x={info.local_x}, y={info.local_y}；version={info.version}"
    )

    version = info.version
    for _ in range(60):  # 最多观察 30 秒
        try:
            if region.changed_since(version):
                info = region.snapshot()      # 重新框选/改框后立刻用新坐标
                version = info.version
                log(f"检测到区域变化，已切换到新坐标 x={info.x}, y={info.y}（version={version}）")

            img = region.capture()            # 子区域当前画面，BGR，(h, w, 3)
            ratio = region.color_ratio(TARGET_BGR, tol=TOLERANCE)
            mean_bgr = region.mean_color()
            log(
                f"子区域画面 {img.shape[1]}×{img.shape[0]}，平均色 BGR={mean_bgr}，"
                f"目标色占比 {ratio:.1%}"
            )

            if ratio >= HIT_RATIO:
                cx, cy = info.center          # 子区域中心的屏幕绝对坐标
                log(f"命中目标色，点击子区域中心：屏幕 ({cx}, {cy})")
                ms.move_to(cx, cy)
                sleep(0.1)
                ms.click()
                break
        except Exception as exc:
            log(f"读取失败：{exc}")
        sleep(0.5)

    log("示例结束。")
