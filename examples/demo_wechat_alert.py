# 示例：识别超时 / 目标消失时发微信告警
# ---------------------------------------------------------------------------
# 用法：
#   1. 在程序里框选屏幕区域并勾选「自动识别」（脚本要从识别结果里读状态）；
#   2. 把下面的 TO 改成你要发给谁（联系人/群名，必须与微信里显示的一致）；
#   3. 加载本脚本并点「运行」。
#
# 通道二选一：
#   * 留空 WEBHOOK：自动读环境变量 YSD_WECHAT_WEBHOOK，再读 outputs/wechat_webhook.txt，
#     都没有则走「微信桌面端界面模拟」（需要微信已登录、窗口可见）。
#   * 填企业微信群机器人地址：直接走 HTTP webhook，更稳，不受界面影响。
# ---------------------------------------------------------------------------

TARGET = "cup"              # 要盯的目标类别名（换成你自己的类别）
TIMEOUT = 10.0              # 等目标出现的超时秒数
DISAPPEAR_SECONDS = 3.0     # 出现之后连续消失多久算「目标消失」
TO = "文件传输助手"          # ← 收件人在这里改
WEBHOOK = ""                # ← 企业微信群机器人地址（可选）

MIN_CONF = 0.35
MAX_AGE_MS = 1500           # 超过这个年龄的结果视为“没有当前结果”


def alert(reason: str) -> None:
    text = f"【屏幕识别告警】{reason}"
    log(text)
    try:
        info = wechat.send(text, to=TO, webhook=WEBHOOK or None, timeout=20)
        log(f"告警已提交: {info}")
    except Exception as exc:
        # 失败不静默：把原因打到程序日志区
        log(f"告警发送失败: {type(exc).__name__}: {exc}")


log(f"等待目标 '{TARGET}'，最多 {TIMEOUT:.0f}s …")
det = detect.wait_for(TARGET, min_conf=MIN_CONF, timeout=TIMEOUT, max_age_ms=MAX_AGE_MS)
if det is None:
    alert(f"{TIMEOUT:.0f}s 内没有识别到 '{TARGET}'（可能未开始/已离开/识别区域不对）")
else:
    log(f"已出现: {det.name} conf={det.conf:.2f} 中心={det.screen_center}")
    # 目标出现后，持续检查它是否消失
    gone_since = None
    watched = 0.0
    while watched < 60.0:
        snap = detect.latest()
        alive = bool(
            snap is not None and snap.age_ms <= MAX_AGE_MS
            and detect.filter(snap, TARGET, MIN_CONF)
        )
        if alive:
            gone_since = None
        else:
            gone_since = gone_since or watched
            if watched - gone_since >= DISAPPEAR_SECONDS:
                alert(f"目标 '{TARGET}' 已消失超过 {DISAPPEAR_SECONDS:.0f}s")
                break
        sleep(0.2)
        watched += 0.2
    else:
        log("观察结束：目标一直在（或未触发告警）")
