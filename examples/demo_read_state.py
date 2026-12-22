"""示例 B：读取键鼠状态 + 由状态驱动一次真实按键注入。

场景：脚本轮询 20 秒，只要检测到鼠标左键处于按下状态，就立刻真实地
      输入一行文字并回车（相当于"你按一下，它替你打字"）。

用到的接口：
    input_state.mouse_position / keys_down / mouse_buttons_down / is_down / poll_events
    kb.type_text / kb.tap / kb.hotkey
"""

DURATION = 20.0      # 监听时长（秒）
POLL_INTERVAL = 0.1  # 轮询间隔（秒）

log("开始监听 20 秒：按住鼠标左键即可触发一次真实输入（F12 急停）")

elapsed = 0.0
fired = 0
while elapsed < DURATION:
    if input_state.is_mouse_down("left"):
        pos = input_state.mouse_position
        log(f"检测到左键按下于 {pos}，注入文本")
        kb.type_text(f"[inject @ {pos[0]},{pos[1]}] ")
        kb.tap("space")
        fired += 1
        sleep(1.0)  # 防止按住不放时连续触发
    else:
        sleep(POLL_INTERVAL)
    elapsed += POLL_INTERVAL

# 打印期间捕获到的部分事件，说明事件队列的用法
events = input_state.poll_events(10)
log(f"共触发 {fired} 次；最近事件: {events}")
log("结束")
