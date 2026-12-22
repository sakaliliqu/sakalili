"""示例：实时读取子区域坐标，并阻塞等待它被移动 / 缩放 / 清除。

运行方式：程序里点「加载脚本」选中本文件 → 勾选风险确认 → 点「运行」。
前提：已框选外层区域，并在预览画面上拖出了一块子区域。
运行时去拖动 / 缩放 / 右键清除那块子区域，脚本会立刻打印变化。

接口说明：
    region.state()              不抛异常，返回 ok / state / version / updated_at / info
    region.wait_for_change()    阻塞等版本变化，不用 while + sleep 轮询
脚本被「停止」或按 F12 时进程会被直接终止，阻塞等待不会拖住停止。
"""

TIMEOUT = 30.0  # 单次等待上限（秒）


def dump(state):
    """打印一份完整、可对账的子区域坐标。"""
    if state["ok"]:
        info = state["info"]
        log(f"子区域 屏幕绝对 x={info.x} y={info.y} w={info.w} h={info.h}"
            f" 中心={info.center} 右下=({info.right},{info.bottom})"
            f" local=({info.local_x},{info.local_y})"
            f" version={info.version} updated_at={info.updated_at:.3f}")
    else:
        # 不可用时 info 一定是 None，不会把旧坐标当当前值
        log(f"子区域不可用：state={state['state']} version={state['version']}"
            f" 原因={state['message']}")


log("读取当前子区域；随后拖动/缩放/清除它，变化会立刻打印（F12 急停）")
state = region.state()
dump(state)
if not state["ok"]:
    log("当前没有可用的子区域：先在预览画面上拖出一块子区域，再重新运行本脚本")

version = state["version"]
rounds = 0
while rounds < 20:
    # 阻塞等待版本变化；版本由程序在移动/缩放/清除/最小化时 +1
    state = region.wait_for_change(version=version, timeout=TIMEOUT)
    if state.get("timeout"):
        log(f"等待 {TIMEOUT:.0f}s 没有变化，当前 state={state['state']}")
        continue
    version = state["version"]
    rounds += 1
    if state["ok"]:
        dump(state)
    else:
        log(f"子区域已消失：state={state['state']} version={version}")
        # 想等它重新出现，可以这样阻塞（超时返回 timeout=True）：
        # state = region.wait_for_change(version=version, timeout=TIMEOUT, want="ok")

log("演示结束")
