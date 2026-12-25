"""示例 A：完整的真实键鼠自动化流程。

演示的能力（全部是真实注入，不是模拟）：
    kb.hotkey / kb.tap / kb.type_text / kb.down / kb.up
    ms.move_to / ms.move / ms.click / ms.double_click / ms.scroll / ms.drag_to
    input_state.*  —— 只是辅助判断，用来看当前键鼠状态

建议操作：
    1. 打开记事本（或任意可输入的输入框），把鼠标停在里面
    2. 回到本程序，加载此脚本，勾选风险确认后点「运行」
    3. 切回记事本，按 F9 触发流程
    4. 想中途停下：按 F12（急停），或点程序里的「停止」

注意：
    * 脚本体是顺序执行的，__name__ 不是 "__main__"，不要依赖 if __name__ == "__main__"。
    * 所有坐标都是物理像素，原点为主屏左上角。
"""

# ---- 可调参数 ----
TRIGGER_KEY = "f9"          # 触发键（F12 保留给程序做急停）
TEXT = "Hello from yolo-screen-detector"
ROUNDS = 2
MOVE_DX, MOVE_DY = 120, 90  # 相对移动演示的偏移量

log("脚本已启动：等待 " + TRIGGER_KEY + " 触发（F12 为急停）")
log(f"当前鼠标位置 {input_state.mouse_position}，已按下按键 {input_state.keys_down}")

key = input_state.wait_for_key(TRIGGER_KEY, timeout=30)
if key is None:
    log("30 秒内没有检测到触发键，脚本结束")
else:
    log(f"检测到 {key}，开始在当前位置执行真实操作")
    try:
        # 1) 记录当前位置，再用相对移动做一个小幅偏移，然后再回到原位
        x0, y0 = input_state.mouse_position
        ms.move(MOVE_DX, MOVE_DY)          # 相对移动
        sleep(0.3)
        ms.move_to(x0, y0)                 # 绝对移动（物理像素）
        sleep(0.2)

        # 2) 单击 -> 输入文本 -> 回车
        for i in range(ROUNDS):
            ms.click()                      # 左键单击（默认 left）
            sleep(0.15)
            kb.type_text(f"{TEXT} #{i + 1}")  # Unicode 输入，中文也可以
            sleep(0.1)
            kb.tap("enter")                 # 单键按下+抬起
            sleep(0.2)
            log(f"第 {i + 1} 轮输入完成")

        # 3) 组合键：Ctrl+A 全选，再按 delete 清掉（真实按键注入）
        kb.hotkey("ctrl", "a")
        sleep(0.2)
        kb.tap("delete")

        # 4) 滚轮：向下滚 3 格（正数向上，负数向下）
        ms.scroll(-3)
        sleep(0.2)

        # 5) 按住左键拖拽（从当前位置拖 200px 向右下），演示 down/up 配对
        sx, sy = input_state.mouse_position
        ms.drag_to(sx + 200, sy + 120, duration=0.3)
        ms.double_click()                   # 双击

        log("流程结束")
    finally:
        kb.release_all_keys()

log("脚本退出；运行器会自动补发所有未释放的按键")
