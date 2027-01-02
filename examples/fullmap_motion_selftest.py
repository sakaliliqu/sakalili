"""全图巡路 · 动作执行器与巡逻状态机离线自测（从 fullmap_motion.py 拆分）。"""
from __future__ import annotations

import fullmap_motion as _fm
from fullmap_motion import *  # noqa: F401,F403

# ---------------- 离线自测（Mock）----------------
class MockDriver:
    def __init__(self):
        self.pressed = set()
        self.events = []

    def key_down(self, k):
        self.pressed.add(k)
        self.events.append(("down", k))

    def key_up(self, k):
        self.pressed.discard(k)
        self.events.append(("up", k))

    def tap(self, k, d):
        self.events.append(("tap", k))

    def swap_direction(self, k):
        """模拟真机 swap_direction：瞬时切换横向方向、无起步延迟。"""
        for old in (KEY_LEFT, KEY_RIGHT):
            if old in self.pressed and old != k:
                self.pressed.discard(old)
                self.events.append(("up", old))
        if k not in self.pressed:
            self.pressed.add(k)
            self.events.append(("down", k))


class _FakeClock:
    def __init__(self):
        self.now = 0.0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


def _selftest():
    from fullmap_graph import PlatformEdge

    def expect(condition, message):
        if not condition:
            raise AssertionError(message)

    def new_mc(get_pos, climbing=None, humanize=None, platform=None,
               quantum=None, log=None):
        drv = MockDriver()
        fake = _FakeClock()
        sleeps = []

        def sleep(seconds):
            sleeps.append(float(seconds))
            fake.sleep(seconds)

        mc = MotionController(drv, get_pos, sleep=sleep, clock=fake.clock,
                              get_is_climbing=climbing, humanize_hold=humanize,
                              get_platform_id=platform, get_quantum=quantum,
                              log=log)
        return mc, drv, sleeps

    # 1. 普通闭环走位。
    pos = [0.0, 0.0]
    def walking_pos():
        if KEY_RIGHT in drv.pressed:
            pos[0] += 10.0
        elif KEY_LEFT in drv.pressed:
            pos[0] -= 10.0
        return tuple(pos)
    mc, drv, _ = new_mc(walking_pos)
    expect(mc.walk_to_x(300) and abs(pos[0] - 300) <= WALK_TOL + 10,
           "普通 walk_to_x 未到位")

    # 1s. 走位标定补样：阻塞期间每拍上报「上一拍按住的方向」（首拍尚未按键=0）。
    pos_s = [0.0, 0.0]
    drv_s = MockDriver()
    fake_s = _FakeClock()
    samples = []

    def sampler_pos():
        if KEY_RIGHT in drv_s.pressed:
            pos_s[0] += 10.0
        elif KEY_LEFT in drv_s.pressed:
            pos_s[0] -= 10.0
        return tuple(pos_s)

    mc_s = MotionController(drv_s, sampler_pos, sleep=fake_s.sleep,
                            clock=fake_s.clock,
                            walk_sampler=lambda d, ph="walk": samples.append(d))
    expect(mc_s.walk_to_x(300), "带采样回调的 walk_to_x 未到位")
    expect(len(samples) >= 5 and samples[0] == 0
           and all(d == 1 for d in samples[1:]),
           "向右走位采样应为「首拍0 + 其余+1」，实际 %r" % (samples[:8],))
    samples.clear()
    pos_s[0] = 400.0
    expect(mc_s.walk_to_x(100), "补样后的反向走位未到位")
    expect(all(d == -1 for d in samples[1:]),
           "向左走位采样应恒为 -1，实际 %r" % (samples[:8],))

    def bad_sampler(_d, _ph="walk"):
        raise RuntimeError("采样异常")

    pos_s[0] = 0.0
    mc_s2 = MotionController(drv_s, sampler_pos, sleep=fake_s.sleep,
                             clock=fake_s.clock, walk_sampler=bad_sampler)
    expect(mc_s2.walk_to_x(300), "采样回调抛异常不应影响走位到位")

    # 1b. 读数跳变造成的 dx 变号不能当"已跨越目标"（否则停在离目标很远处）。
    seq_x = [0.0, 10.0, 20.0, 90.0, 100.0, 110.0]
    idx = [0]
    def jumpy_pos():
        x = seq_x[min(idx[0], len(seq_x) - 1)]
        idx[0] += 1
        return (x, 0.0)
    mc, drv, _ = new_mc(jumpy_pos)
    expect(mc.walk_to_x(105, tolerance=2.0, timeout_sec=5.0),
           "读数跳变后应继续逼近并到位")
    expect(mc.last_walk_priority_interrupted is False, "跳变分支不应标记中断")

    # 1c. 真实跨越（新 |dx| 很小）仍要立即停，不能为修跳变而失去跨越判定。
    seq_x = [0.0, 60.0, 104.0, 111.0]
    idx = [0]
    def cross_pos():
        x = seq_x[min(idx[0], len(seq_x) - 1)]
        idx[0] += 1
        return (x, 0.0)
    mc, drv, _ = new_mc(cross_pos)
    expect(mc.walk_to_x(105, tolerance=2.0, timeout_sec=5.0),
           "真实跨越目标应判到位")

    # 1d. 跳抓起跳点偏差过大时必须放弃（不浪费一次跳跃）。
    edge_far = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=30.0,
                            takeoff_x=0.0, takeoff_y=100.0, landing_x=30.0,
                            target_y=20.0, ladder_id=1, target_ladder_id=1)
    reads = [0]
    def flaky_pos():
        reads[0] += 1
        # 首帧读数在 0（走位立即判到位），复核帧跳到 60：模拟黄点抖动
        return (0.0, 100.0) if reads[0] == 1 else (60.0, 100.0)
    mc, drv, _ = new_mc(flaky_pos)
    expect(not mc.jump_grab(edge_far), "复核实位偏离 takeoff_x 60px 时应放弃跳抓")
    expect(KEY_UP not in drv.pressed, "起跳点不符时不应按下抓绳上键")

    # 1e. 接力方向与抓绳方向相反时，必须先松开残留方向键（否则双方向同按漂移）。
    pos = [130.0, 275.0]
    def relay_pos():
        if KEY_RIGHT in drv.pressed:
            pos[0] += 10.0
        if KEY_LEFT in drv.pressed:
            pos[0] -= 10.0
        return tuple(pos)
    edge_left = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=122.0,
                             takeoff_x=155.0, takeoff_y=275.0, landing_x=122.0,
                             target_y=200.0, ladder_id=1, target_ladder_id=1)
    mc, drv, _ = new_mc(relay_pos)
    mc.climb_ladder = lambda *a, **k: True
    mc.jump_grab(edge_left)          # 从左往右走到 155，绳在左侧 122
    ev = list(drv.events)
    up_right = ev.index(("up", KEY_RIGHT)) if ("up", KEY_RIGHT) in ev else -1
    down_left = ev.index(("down", KEY_LEFT)) if ("down", KEY_LEFT) in ev else -1
    down_jump = ev.index(("down", KEY_JUMP)) if ("down", KEY_JUMP) in ev else -1
    expect(up_right >= 0 and down_jump >= 0 and up_right < down_jump,
           "反向接力残留的右方向键必须在起跳前松开")
    expect(down_left >= 0, "反向接力场景应向左起跳")

    # 2. ±3px 精走必须使用 30/45ms 占空比并松键。
    pos = [0.0, 0.0]
    def duty_pos():
        pulses = len([e for e in drv.events if e == ("up", KEY_RIGHT)])
        pos[0] = 4.0 * pulses
        return pos[0], pos[1]
    mc, drv, sleeps = new_mc(duty_pos)
    expect(mc.walk_to_x(12, tolerance=3, speed_scale=0.5), "占空比精走失败")
    expect(sleeps and max(sleeps) <= 0.010000001 and not drv.pressed,
           "30/45ms 占空比未按 10ms 轮询或松键缺失")

    # 3. 六阶段下跳时长可覆盖，raw Y 有进度时不补跳。
    pos = [0.0, 0.0]
    def down_pos():
        if KEY_DOWN in drv.pressed:
            pos[1] += 4.0
        return tuple(pos)
    mc, drv, sleeps = new_mc(down_pos)
    custom = {key: 1 + i for i, key in enumerate(DOWN_JUMP_TIMINGS)}
    expect(mc.down_jump(timings=custom), "有 raw Y 下落证据时下跳应成功")
    expect(len([e for e in drv.events if e == ("down", KEY_JUMP)]) == 1,
           "已有下落证据仍触发补跳")
    expect(all(custom[key] / 1000.0 in sleeps for key in
               ("pre_neutral_ms", "down_prep_ms", "jump_hold_ms", "post_neutral_ms")),
           "六阶段 timings_override 未生效")
    expect(KEY_DOWN not in drv.pressed and KEY_JUMP not in drv.pressed,
           "下跳结束 DOWN/Jump 未释放")

    # 4. 无 raw Y 进度时补按一次 Jump。
    mc, drv, _ = new_mc(lambda: (0.0, 0.0))
    zeros = {key: 0 for key in DOWN_JUMP_TIMINGS}
    expect(not mc.down_jump(timeout_sec=0, timings=zeros, wait_land_sec=0),
           "完全无位置进度不应伪报下跳成功")
    expect(len([e for e in drv.events if e == ("down", KEY_JUMP)]) == 2,
           "首跳无进度未执行一次补跳")

    # 5. 跑跳失败且仍在源台时，第二次改为先 Jump 后方向。
    edge = PlatformEdge(1, 2, "JUMP_RIGHT", 1.0, takeoff_x=0.0,
                        takeoff_y=0.0, landing_x=50.0, target_y=100.0)
    mc, drv, _ = new_mc(lambda: (0.0, 0.0))
    expect(not mc._run_jump_with_fallback(edge, KEY_RIGHT, 0.5, 0.0),
           "静态位置下跑跳和兜底都应报告失败")
    expect(len([e for e in drv.events if e == ("down", KEY_JUMP)]) == 2,
           "跑跳失败未进入原地跳兜底")

    # 6. 抓梯 150ms 后判 is_climbing，爬行轮询 100ms（S4 后未真正上升按未吸附失败，故模拟爬升）。
    cpos = [0.0, 100.0]
    def _climb_pos():
        if KEY_UP in drv.pressed:
            cpos[1] -= 3.0
        return tuple(cpos)
    mc, drv, sleeps = new_mc(_climb_pos,
                             lambda: KEY_UP in drv.pressed)
    expect(mc.climb_ladder(0, up=True, timeout_sec=0.2), "外部 is_climbing 未被接受")
    expect(CLIMB_GRAB_PRESS_S in sleeps and CLIMB_POLL_S in sleeps,
           "抓梯 150ms 或爬行 100ms 轮询缺失")

    # 7. 单绳跳抓：方向+Jump→计划时刻松方向按 Up→抓中继续爬。
    edge = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=30.0,
                        takeoff_x=0.0, takeoff_y=100.0, landing_x=30.0,
                        target_y=20.0, ladder_id=1, target_ladder_id=1)
    pos = [0.0, 100.0]
    def jump_grab_pos():
        if KEY_UP in drv.pressed:
            pos[0] = 30.0          # 吸附后 x 锁绳轴
            pos[1] -= 3.0
        return tuple(pos)
    mc, drv, _ = new_mc(jump_grab_pos,
                        lambda: KEY_UP in drv.pressed)
    expect(mc.jump_grab(edge), "is_climbing=True 时跳抓应成功")
    seq = [e for e in drv.events]
    expect(("down", KEY_RIGHT) in seq and ("down", KEY_JUMP) in seq
           and ("down", KEY_UP) in seq, "跳抓按键序列缺方向/Jump/Up")
    expect(seq.index(("down", KEY_RIGHT)) < seq.index(("down", KEY_JUMP))
           < seq.index(("down", KEY_UP)), "跳抓按键先后顺序错误")

    # 7b. 空中采样：只观测、不改按键序列；相位应覆盖 pre/jump/air/up。
    phases = []
    pos[0], pos[1] = 0.0, 100.0
    mc, drv, _ = new_mc(jump_grab_pos, lambda: KEY_UP in drv.pressed)
    mc.walk_sampler = lambda d, ph="walk": phases.append(ph)
    expect(mc.jump_grab(edge), "带空中采样的跳抓应成功")
    expect({"pre", "jump", "air", "up"} <= set(phases),
           "空中采样相位不全：%r" % (sorted(set(phases)),))
    expect(drv.events == seq, "空中采样改变了按键序列")

    # 7c. 视频 2:18~2:24「多轨逆包络」：运行时枚举起跳窗并打分选优。
    # 断言语义：起跳点须与角色在绳的同侧（不跨绳），且水平距离落在健康带内；
    # 观测滞后补偿后起跳点可比角色更远离绳（允许先退再跳）→ d ≥ MIN + LAG_PX。
    mc, drv, _ = new_mc(lambda: (150.0, 395.0))
    r = mc._solve_takeoff_live(150.0, 395.0, 100.0, 157.0, 387.0)
    expect(r is not None and r[0] > 100.0
           and JUMP_GRAB_DX_PREF_MIN + JUMP_TAKEOFF_LAG_PX - 0.5
           <= (r[0] - 100.0) <= JUMP_GRAB_DX_PREF_MAX + JUMP_TAKEOFF_LAG_PX + 0.5,
           "实时反解未在绳右侧取到健康带内起跳点（含滞后补偿，实得 %r）" % (r,))
    expect(r is not None
           and (r[0] - 100.0) >= JUMP_GRAB_DX_PREF_MIN + JUMP_TAKEOFF_LAG_PX,
           "起跳点未按观测滞后补偿再远离绳轴（实得 d=%.1f）"
           % ((r[0] - 100.0) if r is not None else -1.0))
    r2 = mc._solve_takeoff_live(55.0, 395.0, 100.0, 157.0, 387.0)
    expect(r2 is not None and r2[0] < 100.0
           and JUMP_GRAB_DX_PREF_MIN + JUMP_TAKEOFF_LAG_PX - 0.5
           <= (100.0 - r2[0]) <= JUMP_GRAB_DX_PREF_MAX + JUMP_TAKEOFF_LAG_PX + 0.5,
           "实时反解未在绳左侧取到健康带内起跳点（含滞后补偿，实得 %r）" % (r2,))
    # bounds：平台边界内才允许退到更远（安全裕量 SAFE_MARGIN）
    r3 = mc._solve_takeoff_live(150.0, 395.0, 100.0, 157.0, 387.0,
                                bounds=(100.0, 200.0))
    expect(r3 is not None and r3[0] <= 200.0 - SAFE_MARGIN,
           "bounds 未限制反解起跳点在平台安全裕量内（实得 %r）" % (r3,))
    # 顶点 H_max 够不到绳底：整条边物理不可行（视频图①「顶点 H_max」）
    expect(mc._solve_takeoff_live(150.0, 900.0, 100.0, 157.0, 387.0) is None,
           "起跳平台过低（顶点够不到绳底）时应判定不可行")
    # 角色在绳轴上：无法确定同向，必须返回 None
    expect(mc._solve_takeoff_live(100.0, 395.0, 100.0, 157.0, 387.0) is None,
           "角色正处绳轴时不应给出起跳点")

    # 7d. A（贴绳原地跳）：距绳过近（抛物线无反解）时改走原地抓，
    # 并按住朝绳方向 + 跳 + 上。
    near_edge = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=30.0,
                             takeoff_x=None, takeoff_y=100.0, landing_x=30.0,
                             target_y=20.0, ladder_id=1, target_ladder_id=1,
                             rope_y_top=0.0, rope_y_bot=200.0)
    npos = [35.0, 100.0]
    def near_pos():
        if KEY_UP in drv.pressed:
            npos[1] -= 3.0
        return tuple(npos)
    mc, drv, _ = new_mc(near_pos, lambda: KEY_UP in drv.pressed)
    _walk_calls = []
    _orig_walk = mc.walk_to_x
    mc.walk_to_x = lambda *a, **k: (_walk_calls.append(a), _orig_walk(*a, **k))[1]
    expect(mc.jump_grab(near_edge)
           and ("down", KEY_JUMP) in drv.events and ("down", KEY_UP) in drv.events,
           "贴绳（距绳过近）未走原地抓，或缺跳/上按键")
    expect(("down", KEY_LEFT) not in drv.events and ("down", KEY_RIGHT) not in drv.events,
           "S1：已在 ±12 抓绳窗内时不应再按方向键（会被推出窗）")
    expect(not _walk_calls, "A 贴绳原地跳在 ±12 窗内不应先走位到绳轴（实走 %r）" % (_walk_calls,))

    # 7e. S2（29c）：距绳 17px（12~41 区间）先走位对齐到 ≤12 再竖跳，不能原地竖跳（窗外必失败）。
    far_edge = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=30.0,
                            takeoff_x=None, takeoff_y=100.0, landing_x=30.0,
                            target_y=20.0, ladder_id=1, target_ladder_id=1,
                            rope_y_top=0.0, rope_y_bot=200.0)
    fpos = [47.0, 100.0]
    def far_pos():
        if KEY_UP in drv.pressed:
            fpos[1] -= 3.0
        return tuple(fpos)
    mc, drv, _ = new_mc(far_pos, lambda: KEY_UP in drv.pressed)
    _far_walk = []
    def _fake_walk_far(tx, **kw):
        _far_walk.append(tx)
        fpos[0] = tx
        return True
    mc.walk_to_x = _fake_walk_far
    expect(mc.jump_grab(far_edge) and _far_walk and abs(_far_walk[0] - 30.0) <= 4.0 + 1e-6,
           "S2：距绳 17px 应先走位到绳轴 ±4px 对齐窗内再原地跳")
    expect(("down", KEY_LEFT) not in drv.events and ("down", KEY_RIGHT) not in drv.events,
           "S2：对齐后（±12 窗内）竖跳不应再按方向键")

    # 8. 跑跳抓绳失败必须调用原地抓兜底。
    mc, drv, _ = new_mc(lambda: (0.0, 100.0))
    called = []
    mc.static_rope_grab = lambda *args, **kwargs: called.append(True) or True
    expect(mc.jump_grab(edge, from_bounds=(-20, 50)) and called,
           "跳抓失败未转原地抓兜底")

    # 9. 双绳侧跳先定位 takeoff_y，再按目标绳方向跳抓。
    rope_edge = PlatformEdge(1, 2, "JUMP_ROPE_RIGHT", 1.0, trigger_x=100.0,
                             takeoff_x=100.0, takeoff_y=-50.0, landing_x=150.0,
                             target_y=-111.0, ladder_id=1, target_ladder_id=2)
    pos = [100.0, -50.0]
    def rope_side_pos():
        if KEY_UP in drv.pressed:
            pos[0] = 150.0        # 抓上目标绳后 x 锁绳轴
            pos[1] -= 3.0
        return tuple(pos)
    mc, drv, _ = new_mc(rope_side_pos,
                        lambda: KEY_UP in drv.pressed)
    positioned = []
    mc.climb_ladder = lambda *args, **kwargs: positioned.append(kwargs.get("stop_y")) or True
    expect(mc.rope_side_jump(rope_edge) and positioned == [-50.0],
           "双绳侧跳未先在源绳定位 takeoff_y")
    expect(("down", KEY_RIGHT) in drv.events and ("down", KEY_UP) in drv.events,
           "双绳侧跳方向/目标抓绳键缺失")

    # 10. 同图传送：精确走位后 Up 150ms。
    portal = PlatformEdge(1, 2, "PORTAL", 0.0, trigger_x=0.0,
                          landing_x=0.0, target_y=0.0)
    mc, drv, sleeps = new_mc(lambda: (0.0, 0.0))
    expect(mc.use_portal(portal)
           and any(0.10 - 1e-9 <= v <= 0.22 + 1e-9 for v in sleeps),
           "同图 PORTAL Up 时序错误（#16 应 0.10~0.22 随机保持）")

    # 11. 自然下走：越过台沿、接近落点松方向、raw Y 到目标才成功。
    pos = [90.0, 0.0]
    def drop_pos():
        if KEY_RIGHT in drv.pressed:
            pos[0] += 10.0
        if pos[0] >= 104.0:
            pos[1] = min(200.0, pos[1] + 25.0)
        return tuple(pos)
    mc, drv, _ = new_mc(drop_pos)
    expect(mc.walk_off_drop(KEY_RIGHT, 104.0, 128.0, 200.0),
           "自然下走闭环未到目标落点")
    expect(KEY_RIGHT not in drv.pressed, "自然下走后方向键未释放")

    # 12. 攻击优先中断立即刹车。
    mc, drv, _ = new_mc(lambda: (0.0, 0.0))
    mc.priority_interrupt_checker = lambda: True
    expect(not mc.walk_to_x(1000) and mc.last_walk_priority_interrupted
           and not drv.pressed, "攻击优先中断未立即刹车")
    # 占空比按住期间也必须每 10ms 检查，不等完整 30/45ms 结束。
    mc, drv, sleeps = new_mc(lambda: (0.0, 0.0))
    interrupt_checks = []
    def delayed_interrupt():
        interrupt_checks.append(1)
        return len(interrupt_checks) >= 3
    mc.priority_interrupt_checker = delayed_interrupt
    expect(not mc.walk_to_x(20.0, speed_scale=0.5)
           and mc.last_walk_priority_interrupted and not drv.pressed
           and sleeps == [0.01], "占空比等待内未按 10ms 中断")
    # 13. 固定按键保持时长必须经宿主拟人化；松键本身仍立即执行。
    samples = []
    def human_hold(seconds):
        samples.append(float(seconds))
        return float(seconds) * 1.10
    mc, drv, sleeps = new_mc(lambda: (0.0, 0.0), humanize=human_hold)
    portal = PlatformEdge(1, 2, "PORTAL", 0.0, trigger_x=0.0,
                          landing_x=0.0, target_y=0.0)
    expect(mc.use_portal(portal) and len(samples) == 1
           and 0.10 - 1e-9 <= samples[0] <= 0.22 + 1e-9
           and any(abs(v - samples[0] * 1.10) < 1e-9 for v in sleeps),
           "PORTAL Up 保持时长未走 0.10~0.22 随机区间或绕过 humanize_hold")
    expect(not drv.pressed, "拟人化采样后 PORTAL 未立即松键")

    # 14. 30/45ms 占空比的按下与释放间隔均采样，不能只对 tap() 做表面接入。
    samples = []
    pos = [0.0, 0.0]
    mc, drv, sleeps = new_mc(duty_pos, humanize=human_hold)
    expect(mc.walk_to_x(12, tolerance=3, speed_scale=0.5),
           "拟人化占空比精走失败")
    expect(0.03 in samples and 0.045 in samples
           and sleeps and max(sleeps) <= 0.010000001,
           "30/45ms 占空比未完整采样或未按 10ms 轮询")
    expect(not drv.pressed, "拟人化占空比收尾仍有按键未释放")
    # 15. 位移停滞必须按文档 3.5s/12px，而不是旧 1.2s 单帧抖动。
    mc, drv, sleeps = new_mc(lambda: (0.0, 0.0))
    expect(not mc.walk_to_x(1000, timeout_sec=4.0)
           and mc.last_stuck_reason == "位移停滞3.5s/12px" and not drv.pressed,
           "3.5s/12px 位移停滞判据未生效")
    # 15b. 位置读数连续丢失不能盲按方向键：≥WALK_POS_LOST_STOP_S 立即松键退出。
    mc, drv, sleeps = new_mc(lambda: None)
    expect(not mc.walk_to_x(1000, timeout_sec=5.0)
           and not drv.pressed
           and "位置读数丢失" in str(mc.last_stuck_reason),
           "位置读数丢失时应松键退出而不是盲走")

    # 15c. #17 换向交给驱动转身过渡：driver 声明 handles_direction_switch 时，
    #      walk_to_x 不得先 key_up 旧方向（否则 driver._held 被清空，退化成重新起步停顿）。
    class _TurnDriver(MockDriver):
        handles_direction_switch = True

    drv_t = _TurnDriver()
    fake_t = _FakeClock()
    t_seq = [0.0, 40.0, 130.0]
    t_idx = [0]

    def turn_pos():
        x = t_seq[min(t_idx[0], len(t_seq) - 1)]
        t_idx[0] += 1
        return (x, 0.0)

    mc_t = MotionController(drv_t, turn_pos, sleep=fake_t.sleep, clock=fake_t.clock)
    mc_t.walk_to_x(100.0, tolerance=2.0, timeout_sec=0.2)
    ev_t = list(drv_t.events)
    i_down_left = ev_t.index(("down", KEY_LEFT)) if ("down", KEY_LEFT) in ev_t else -1
    i_up_right = ev_t.index(("up", KEY_RIGHT)) if ("up", KEY_RIGHT) in ev_t else 10 ** 9
    expect(i_down_left >= 0 and i_down_left < i_up_right,
           "换向应先 key_down 新方向交给驱动转身过渡，不应预先 key_up 旧方向")

    # 15d. #10 提前松键：连续位置模式下按估速提前松键，在越过目标线前先松，滑行/补按后到位。
    sim = {"x": 0.0, "released_x": None, "coast_left": 0.0}
    drv_l = MockDriver()
    clock_l = _FakeClock()
    orig_up = drv_l.key_up

    def lead_key_up(k):
        if k == KEY_RIGHT and KEY_RIGHT in drv_l.pressed and sim["released_x"] is None:
            sim["released_x"] = sim["x"]
            sim["coast_left"] = 0.05
        orig_up(k)

    drv_l.key_up = lead_key_up

    def lead_sleep(dt):
        clock_l.sleep(dt)
        if KEY_RIGHT in drv_l.pressed:
            sim["x"] += 125.0 * dt
        elif sim["coast_left"] > 0.0:
            step = min(dt, sim["coast_left"])
            sim["x"] += 125.0 * step
            sim["coast_left"] -= step

    mc_l = MotionController(
        drv_l, lambda: (round(sim["x"]), 0.0), sleep=lead_sleep, clock=clock_l.clock,
        get_fine_x=lambda: sim["x"], get_world_scale=lambda: (1.0, 1.0))
    expect(mc_l.walk_to_x(100.0, tolerance=2.0, timeout_sec=5.0)
           and sim["released_x"] is not None and sim["released_x"] < 100.0
           and not drv_l.pressed,
           "#10 提前松键：应在越过目标线前先松键滑行，而不是冲过目标线才急停")

    # 15e. #11 占空比只在最后 DUTY_FINE_PX 内启用；续按传 react=False 跳过起步反应。
    class _ReactDriver(MockDriver):
        supports_react_kw = True

        def __init__(self, xs):
            super().__init__()
            self.xs = xs
            self.up_xs = []
            self.react_flags = []

        def key_down(self, k, react=True):
            self.react_flags.append((k, bool(react)))
            super().key_down(k)

        def key_up(self, k):
            if k == KEY_RIGHT and KEY_RIGHT in self.pressed:
                self.up_xs.append(self.xs[0])
            super().key_up(k)

    xr = [0.0]
    drv_r = _ReactDriver(xr)
    fake_r = _FakeClock()

    def react_sleep(dt):
        fake_r.sleep(dt)
        if KEY_RIGHT in drv_r.pressed:
            xr[0] += 125.0 * dt

    mc_r = MotionController(drv_r, lambda: (xr[0], 0.0), sleep=react_sleep,
                            clock=fake_r.clock, get_quantum=lambda: 2.0)
    expect(mc_r.walk_to_x(60.0, tolerance=3.0, timeout_sec=3.0, speed_scale=0.5),
           "#11 长距离 speed_scale=0.5 走位未到位")
    expect(drv_r.up_xs and min(drv_r.up_xs) >= 60.0 - DUTY_FINE_PX - 2.0,
           "#11 长距离阶段不应走 30/45ms 占空比（首次松开应在距目标 %dpx 内），首次松开 x=%s"
           % (DUTY_FINE_PX, drv_r.up_xs[:1]))
    expect(drv_r.react_flags and drv_r.react_flags[0] == (KEY_RIGHT, True)
           and any(k == KEY_RIGHT and (not react) for k, react in drv_r.react_flags[1:]),
           "#11 占空比续按应传 react=False 跳过起步反应延迟")

    # 15f. #14 跳抓失败等落地：位置还在变化时不能立刻返回，稳定 ≥0.10s 才算落地。
    fake_f = _FakeClock()

    def fall_pos():
        if fake_f.clock() < 0.12:
            return (100.0, 200.0 + 500.0 * fake_f.clock())
        return (100.0, 260.0)

    mc_f = MotionController(MockDriver(), fall_pos, sleep=fake_f.sleep,
                            clock=fake_f.clock)
    expect(mc_f._wait_rope_fall_landing(timeout_sec=0.6)
           and fake_f.clock() >= 0.12 + 0.10 - 1e-6,
           "#14 跳抓失败后应等位置稳定落地（≥0.10s 不动）而不是固定 0.2s 立刻再跳")

    # 16. 执行中观察到第三平台，立即中断首边，不等 3.5s 动作超时。
    mc, drv, sleeps = new_mc(lambda: (0.0, 0.0), platform=lambda: 3)
    expect(not mc.execute_edge(edge) and mc.last_execution.get("unexpected_platform") == 3
           and not sleeps and not drv.pressed,
           "V5 意外平台未在首个执行循环立即中断")

    # 17. is_climbing=True 但 2s 无 Y 进度是卡死，不能伪报爬梯成功。
    mc, drv, _ = new_mc(lambda: (0.0, 0.0), lambda: KEY_UP in drv.pressed)
    expect(not mc.climb_ladder(0, up=True, timeout_sec=3.0)
           and mc.last_execution.get("climb_stuck") and not drv.pressed,
           "爬梯 2.0s 无 Y 进度仍被伪报成功")

    # 18. 第三级连续下跳到无下落证据为止，不无限盲按。
    mc, drv, _ = new_mc(lambda: (0.0, 0.0))
    drops = iter([True, True, False])
    mc.down_jump = lambda **kwargs: next(drops)
    expect(mc.force_drop_to_bottom() == 2, "强制下跳重置次数/停止条件错误")
    # 19. 16px 量化走位：档内偏差（<0.7 档）直接判到位，不产生任何方向点动。
    mc, drv, _ = new_mc(lambda: (96.0, 0.0), quantum=lambda: 16.0)
    expect(mc.walk_to_x(100.0, tolerance=3.0, timeout_sec=2.0),
           "量化=16 时 4px 偏差应按 0.7 档放宽判到位")
    expect(not [e for e in drv.events if e[0] == "down"],
           "量化档内偏差不应产生方向键（小碎步）")
    mc, drv, _ = new_mc(lambda: (96.0, 0.0))
    expect(not mc.walk_to_x(100.0, tolerance=3.0, timeout_sec=1.0)
           and [e for e in drv.events if e[0] == "down"],
           "无量化信息时仍须按原容差走位（不能被放宽逻辑改写）")

    # 20. 16px 量化爬梯：跳过 ±3px 精调，盲扫步长取一档，日志标注量化值。
    logs = []
    mc, drv, _ = new_mc(lambda: (300.0, 0.0), climbing=lambda: False,
                        quantum=lambda: 16.0, log=logs.append)
    walks = []
    taps = []
    mc.walk_to_x = lambda *a, **k: walks.append(k) or True
    mc._tap_dir = lambda k, s, *a, **kw: taps.append((k, float(s)))
    expect(not mc.climb_ladder(300.0, up=True, timeout_sec=1.0),
           "静态位置抓不中时爬梯应返回 False")
    expect(not walks, "量化=16 时不应再做 ±3px 占空比精调")
    # #13 起扫描点随机：方向左右皆可，步长约 1~2 档 ×0.7~1.3（16px 基准）
    expect(taps and taps[0][0] in (KEY_LEFT, KEY_RIGHT)
           and 0.7 * 16.0 / CLIMB_SPEED_EST - 1e-6 <= taps[0][1]
           <= min(0.30, 2.6 * 16.0 / CLIMB_SPEED_EST) + 1e-6,
           "量化=16 时盲扫步长应约 1~2 档（该步 %.3fs）"
           % (taps[0][1] if taps else -1.0))
    expect(any("量化=16.0px" in s and "扫描步长 16.0px" in s for s in logs),
           "爬梯未输出量化日志")

    # 21. 粗对齐已落入 CLIMB_ALIGN_TOL 时，不再额外触发 30/45ms 占空比小碎步。
    mc, drv, _ = new_mc(lambda: (307.0, 0.0), climbing=lambda: False,
                        quantum=lambda: 0.0)
    walks = []
    mc.walk_to_x = lambda *a, **k: walks.append(k) or True
    mc.climb_ladder(300.0, up=True, timeout_sec=1.0)
    expect(not walks, "已在粗对齐容差内时不应触发 30/45ms 占空比小碎步")

    # 22. 跳抓按「实位」重算抓绳时刻；B 路径起跳后立即按住 Up 并保持（不再等时刻）。
    logs = []
    pos22 = [10.0, 100.0]

    def pos22_fn():
        if KEY_UP in drv.pressed:
            pos22[0] = 30.0
            pos22[1] -= 3.0
        return tuple(pos22)

    mc, drv, _ = new_mc(pos22_fn, log=logs.append)
    mc.walk_to_x = lambda *a, **k: True
    mc._climb_until_top = lambda *a, **k: True
    edge_near = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=30.0,
                             takeoff_x=0.0, takeoff_y=100.0, landing_x=30.0,
                             target_y=20.0, ladder_id=1, target_ladder_id=1)
    expect(mc.jump_grab(edge_near), "实位偏差 10px 内应允许跳抓（吸附按攀爬轨迹确认）")
    _t_real = MotionController.grab_time_for(20.0)
    _t_plan = MotionController.grab_time_for(30.0)
    expect(any(("t*=%.3fs" % _t_real) in s for s in logs) and _t_real < _t_plan,
           "跳抓未按实位重算抓绳时刻（计划 %.3fs / 实得 %.3fs）" % (_t_plan, _t_real))
    # 22b. B 路径：松跳键后立即松方向、按住 Up 并保持全程。
    expect(any("起跳后立即按住 Up" in s for s in logs),
           "B 路径未走「起跳后立即按住 Up 并保持」")
    _ev = drv.events
    expect(("down", KEY_JUMP) in _ev and ("up", KEY_JUMP) in _ev
           and ("down", KEY_UP) in _ev
           and _ev.index(("up", KEY_JUMP)) < _ev.index(("down", KEY_UP)),
           "Up 未在松跳键后立刻按住：%r" % (_ev[:12],))
    # 22c. 假吸附：几何/外部 climbing=True 且飞过绳轴，但没真爬（y 不升、锁轴<0.25s）→ 不得判吸附。
    hit_logs = []
    hit = {"n": 0}

    def flythrough_pos():
        hit["n"] += 1
        # 两次读数在绳轴（之后离开）：贴轴时间 0.03s 远小于 0.25s
        return (30.0, 100.0) if hit["n"] in (2, 3) else (60.0, 100.0)

    mc2, drv2, _ = new_mc(flythrough_pos, climbing=lambda: True,
                          log=hit_logs.append)
    expect(not mc2._wait_rope_attach(30.0, None, timeout_sec=0.4),
           "几何 on_rope=True 但无真实攀爬证据时不得判吸附成功")
    expect(any("未吸附" in s for s in hit_logs), "未吸附时应打未吸附日志")

    # 22d. 观察-10：连续估计 _fine_x 漂出 ±12 锁定窗，但量化 raw x 贴轴且真实攀爬 → 应判吸附。
    drift_logs = []
    drv3 = MockDriver()
    fake3 = _FakeClock()
    drift_pos = [24.0, 100.0]

    def drift_pos_fn():
        if KEY_UP in drv3.pressed:
            drift_pos[1] -= 3.0
        return tuple(drift_pos)

    mc3 = MotionController(drv3, drift_pos_fn, sleep=fake3.sleep, clock=fake3.clock,
                           get_fine_x=lambda: 15.0, log=drift_logs.append)
    expect(mc3._wait_rope_attach(30.0, None, timeout_sec=0.6),
           "观察-10 回归：_fine_x 越界但 raw x 贴轴且真实攀爬时应判吸附")

    # 22e. S4（29c 假阳性）：raw 飞出窗（690 vs 绳 671）时，即便 _fine_x 仍在窗内也不得判吸附。
    fp_logs = []
    drv4 = MockDriver()
    fake4 = _FakeClock()
    fp_state = {"n": 0}

    def fp_pos():
        fp_state["n"] += 1
        n = fp_state["n"]
        if n <= 2:
            return (674.0, 100.0)
        # 被推出窗并持续横移（690→706→… 每 2 帧 +16 档），y 仍在升
        return (674.0 + 16.0 * ((n - 1) // 2), 100.0 - 3.0 * n)

    mc5 = MotionController(drv4, fp_pos, sleep=fake4.sleep, clock=fake4.clock,
                           get_fine_x=lambda: 15.0, log=fp_logs.append)
    expect(not mc5._wait_rope_attach(671.0, None, timeout_sec=0.5),
           "S4：raw 横飞出窗时不得靠滞后 fine_x 判吸附（假 rope_seen）")

    # 22f. 2026-12-17 40002：挂绳后 raw x 比 rope_x(587) 偏 −18（569）且逐档横移 602→588→569，
    # 之前 ±16 容差把真爬上绳（y 357→166）判成未吸附 → 8/8 失败死循环；
    # 放宽 ±24 + 波动 ≤12 后应吸附。
    off_logs = []
    drv6 = MockDriver()
    fake6 = _FakeClock()
    off_state = {"n": 0}
    off_seq = [602.0, 602.0, 588.0, 588.0, 588.0, 569.0]     # 逐档横移

    def off_pos():
        i = off_state["n"]
        off_state["n"] += 1
        x = off_seq[i] if i < len(off_seq) else 569.0
        return (x, 330.0 - 3.0 * i)

    mc7 = MotionController(drv6, off_pos, sleep=fake6.sleep, clock=fake6.clock,
                           log=off_logs.append)
    expect(mc7._wait_rope_attach(587.0, None, timeout_sec=1.6),
           "40002 回归：raw x 偏 −18 且逐档横移的挂绳应判吸附（±24 + 波动≤12）")


    # 23. BUG-13：绳顶未脱离时补跳两次并报失败；已脱离时不得补跳。
    stuck_logs = []
    pos = [50.0, 100.0]
    def climbing_pos():
        pos[1] -= 30.0                        # 模拟一直爬到绳顶
        return tuple(pos)
    mc, drv, _ = new_mc(climbing_pos, climbing=lambda: True,
                        log=stuck_logs.append)
    expect(not mc._finish_attached_rope((0.0, 100.0)),
           "绳顶未脱离时 _finish_attached_rope 应返回失败")
    expect(sum("绳顶未脱离" in s for s in stuck_logs) == 2,
           "绳顶未脱离未按两次补跳留痕")
    once = {"n": 0}

    def climbing_once():
        once["n"] += 1
        return once["n"] == 1

    pos2 = [50.0, 100.0]
    def climbing_pos2():
        pos2[1] -= 30.0
        return tuple(pos2)
    ok_logs = []
    mc2, drv2, _ = new_mc(climbing_pos2, climbing=climbing_once,
                          log=ok_logs.append)
    expect(mc2._finish_attached_rope((0.0, 100.0)), "补跳脱离后应判成功")
    expect(sum("绳顶未脱离" in s for s in ok_logs) == 1,
           "补跳一次即脱离时不应重复补跳")
    # 23b. 绳顶真未脱离时必须「方向键+跳」同时按住（单按跳在绳上无效）。
    ev_dis = list(drv2.events)
    _d_dir = next((i for i, e in enumerate(ev_dis)
                   if e[0] == "down" and e[1] in (KEY_LEFT, KEY_RIGHT)), -1)
    _d_jmp = next((i for i, e in enumerate(ev_dis)
                   if e == ("down", KEY_JUMP)), -1)
    _u_dir = next((i for i, e in enumerate(ev_dis)
                   if i > _d_dir and e[0] == "up" and e[1] in (KEY_LEFT, KEY_RIGHT)), -1)
    expect(_d_dir >= 0 and _d_jmp > _d_dir and _u_dir > _d_jmp,
           "绳顶脱离必须同时按住方向键+跳：%r" % (ev_dis,))
    # 23c. 已到达目标平台（pid=to_id 且高度贴面）时，即使纯几何 on_rope=True 也不得补跳。
    from types import SimpleNamespace as _SNS23
    done_logs = []
    pos23 = [50.0, 100.0]
    def climbing_done_pos():
        pos23[1] = max(55.0, pos23[1] - 30.0)
        return tuple(pos23)
    mc23, drv23, _ = new_mc(climbing_done_pos, climbing=lambda: True,
                            platform=lambda: 2, log=done_logs.append)
    mc23._active_edge = PlatformEdge(1, 2, "CLIMB_UP", 1.0, trigger_x=50.0, target_y=100.0)
    mc23.graph = _SNS23(nodes={2: _SNS23(x_min=0.0, x_max=100.0, y=100.0)})
    expect(mc23._finish_attached_rope((0.0, 100.0)),
           "已站上目标平台时即使几何 on_rope=True 也应直接成功")
    expect(not any(e == ("down", KEY_JUMP) for e in drv23.events),
           "已到达目标平台后不应再多跳一下：%r" % (drv23.events,))

    # 24. 方案-1：分段加速模型反解 t*（匀速 Δx/125 会把时刻算早，必然抓空）。
    _t50 = MotionController.grab_time_for(50.0)
    expect(abs(MotionController._jump_x(_t50) - 50.0) < 0.6,
           "分段模型反解不自洽：x(t*)≠Δx")
    expect(_t50 > 50.0 / JUMP_VX, "分段模型 t* 未比匀速模型更晚（起始加速段被忽略）")
    expect(MotionController.grab_time_for(2.0) < JUMP_V_MAX / JUMP_A_PUSH,
           "加速段内未走二次解 x=½at²")
    expect(MotionController.grab_time_for(80.0) > _t50, "t* 未随距离单调")

    # 25. 方案-1：y(t*) 不在绳界 [y_top,y_bot] 内时必须放弃本次（跳了也抓不上）。
    logs = []
    mc, drv, _ = new_mc(lambda: (0.0, 100.0),
                        climbing=lambda: KEY_UP in drv.pressed,
                        log=logs.append)
    mc.walk_to_x = lambda *a, **k: True
    mc._climb_until_top = lambda *a, **k: True
    edge_win = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=30.0,
                            takeoff_x=0.0, takeoff_y=100.0, landing_x=30.0,
                            target_y=-50.0, ladder_id=1, target_ladder_id=1,
                            rope_y_top=-100.0, rope_y_bot=0.0)
    expect(not mc.jump_grab(edge_win), "y(t*) 低于绳底时仍起跳")
    expect(any("跳窗不成立" in s for s in logs),
           "y(t*) 不在绳界时未打跳窗不成立日志")

    # 26. 05 §9.2：安全裕量随移速缩放（100%→25、140%→35、上限 35）。
    expect(effective_safe_margin(100) == SAFE_MARGIN, "100% 移速安全裕量应保持 25px")
    expect(effective_safe_margin(140) == SAFE_MARGIN_MAX, "140% 移速安全裕量应为 35px")
    expect(effective_safe_margin(200) == SAFE_MARGIN_MAX, "高移速安全裕量应被 35px 上限夹住")
    expect(effective_safe_margin(80) == SAFE_MARGIN, "低速时安全裕量不应低于 25px")
    # 26b. 同一个目标在 100% 与 140% 移速下，刹车边界必须不同（25 vs 35）。
    mc, drv, _ = new_mc(lambda: (275.0, 0.0))
    mc.speed_pct = 100.0
    expect(mc.walk_to_x(1000, tolerance=1.0, platform_bounds=(0.0, 300.0)),
           "100% 移速时目标应被夹到 275 并立即到位")
    expect(not any(e[0] == "down" for e in drv.events),
           "100% 移速夹到 275 后不应再按方向键")
    mc, drv, _ = new_mc(lambda: (275.0, 0.0))
    mc.speed_pct = 140.0
    mc.walk_to_x(1000, tolerance=1.0, timeout_sec=0.05,
                 platform_bounds=(0.0, 300.0))
    expect(any(e == ("down", KEY_LEFT) for e in drv.events),
           "140% 移速应把刹车边界收到 265 并向左走")

    # 27. 05 §4.1 外力位移：被撞后退时只登记 external_push 并继续逼近。
    seq = [0.0, 10.0, 20.0, 4.0, 14.0, 24.0, 34.0, 44.0, 54.0, 64.0]
    idx = [0]
    def pushed_pos():
        x = seq[min(idx[0], len(seq) - 1)]
        idx[0] += 1
        return (x, 0.0)
    mc, drv, _ = new_mc(pushed_pos)
    expect(mc.walk_to_x(60, tolerance=2.0, timeout_sec=5.0),
           "被撞后退后仍应继续逼近并到位")
    expect(mc.last_execution.get("external_push") is True,
           "反方向跨格跳变未登记 external_push 证据")
    expect(mc.last_walk_priority_interrupted is False,
           "外力诊断不应误判为攻击中断")

    # 29. 斜坡连续面 WALK_RIGHT：不按跳键，只走位到 landing_x。
    walk_targets = []
    mc, drv, _ = new_mc(lambda: (30.0, 100.0))
    mc.walk_to_x = lambda tx, **kw: (walk_targets.append(float(tx)), True)[1]
    walk_edge = PlatformEdge(1, 2, "WALK_RIGHT", 0.5, trigger_x=10.0, takeoff_x=10.0,
                             landing_x=60.0, target_y=100.0)
    expect(mc.execute_edge(walk_edge), "WALK_RIGHT 执行失败")
    expect(walk_targets and abs(walk_targets[-1] - 60.0) < 1e-6,
           "WALK_RIGHT 未走向 landing_x")
    expect(not any(e[0] in ("down", "tap") and len(e) > 1 and e[1] == mc.jump_key
                   for e in drv.events),
           "WALK_RIGHT 不应按跳跃键")

    # 30. 29a：V5 意外平台需「贴面 + 稳定」——下落途中不贴面不判，贴面 0.12s 后才判。
    v5_logs = []
    drv5 = MockDriver()
    fake5 = _FakeClock()
    v5_state = {"pid": 3, "wy": 186.0, "sy": 110.0}     # 差 76px：下落途中误归
    mc6 = MotionController(drv5, lambda: (1047.0, v5_state["wy"]),
                           sleep=fake5.sleep, clock=fake5.clock,
                           get_platform_id=lambda: v5_state["pid"],
                           get_snapped_pos=lambda: (1047.0, v5_state["sy"]),
                           log=v5_logs.append)
    mc6._active_edge = PlatformEdge(1, 2, "WALK_RIGHT_DROP", 1.0, target_y=100.0)
    expect(not mc6._unexpected_platform(),
           "29a：下落途中 y 不贴面不应判 V5（意外平台误归）")
    v5_state["wy"] = 350.0
    v5_state["sy"] = 350.0                               # 真落到台面
    expect(not mc6._unexpected_platform(),
           "29a：首次贴面只记候选，不应立即判 V5")
    fake5.sleep(0.15)
    expect(mc6._unexpected_platform(), "29a：贴面持续 ≥0.12s 应判 V5")

    # 31. #37：_wait_for_landing 必须等 x 真正进入目标平台范围（to_bounds）才判落地。
    land = {"x": 942.0, "y": 230.0}
    mc7, _drv7, _ = new_mc(lambda: (land["x"], land["y"]))
    jump_edge = PlatformEdge(15, 13, "JUMP_RIGHT", 1.0, takeoff_x=916.0,
                             takeoff_y=335.0, landing_x=950.0, target_y=275.0)
    expect(not mc7._wait_for_landing(jump_edge, timeout_sec=0.09,
                                     to_bounds=(951.0, 1299.0)),
           "#37：x 未进入目标平台范围（942<951）不应判落地")
    expect(not mc7.last_execution.get("landing_seen"),
           "#37：空中提前判 landing_seen")
    land["x"] = 974.0
    expect(mc7._wait_for_landing(jump_edge, timeout_sec=0.2,
                                 to_bounds=(951.0, 1299.0))
           and mc7.last_execution.get("landing_seen"),
           "#37：x 进入目标平台范围（974）应判落地")

    # 32. #37：普通侧跳取有效起跳窗里离目标沿最远的一端，不再用贴沿 takeoff_x。
    side_targets = []
    mc8, _drv8, _ = new_mc(lambda: (600.0, 155.0))
    mc8.walk_to_x = lambda tx, **kw: (side_targets.append(float(tx)), True)[1]
    mc8._run_jump_with_fallback = lambda *a, **kw: True
    side_edge = PlatformEdge(12, 10, "JUMP_RIGHT", 1.0, trigger_x=644.0,
                             trigger_x_range=(634.0, 644.0),
                             takeoff_x=644.0, takeoff_x_range=(634.0, 644.0),
                             takeoff_y=155.0, landing_x=706.5, target_y=95.0)
    expect(mc8.execute_edge(side_edge), "#37：侧跳执行失败")
    expect(side_targets and abs(side_targets[-1] - 634.0) < 1e-6,
           "#37：JUMP_RIGHT 应取 takeoff_x_range 离目标沿最远端 634，实际 %r" % side_targets)

    # 2026-12-21：抓绳/爬绳关键阶段（起跳→吸附→到顶）rope_critical=True，结束后复位。
    from types import SimpleNamespace as _SNS
    mc_rc, _drv_rc, _ = new_mc(lambda: (0.0, 0.0))
    _rc_seen = []
    mc_rc._execute_edge_impl = lambda edge, *a, **k: (
        _rc_seen.append(mc_rc.rope_critical) or True)
    mc_rc.execute_edge(_SNS(action="JUMP_GRAB", from_id=1, to_id=2))
    expect(_rc_seen == [True] and mc_rc.rope_critical is False,
           "rope_critical：抓绳执行期间应 True、结束复位")
    mc_rc.execute_edge(_SNS(action="WALK_RIGHT", from_id=1, to_id=2))
    expect(_rc_seen == [True, False], "rope_critical：非绳类动作不应置位")

    print("[self-test] MotionController 35 组断言全绿：走位/占空比/六阶段下跳/补跳/"
          "跑跳兜底/抓爬/跳抓/双绳/传送/恢复/掉层即停/全链路时长采样/"
          "量化容差/量化爬梯/实位重算/绳顶脱离/分段加速模型/绳界校验/"
          "移速边距缩放/外力位移诊断/走位标定补样/观察-10 吸附判据/斜坡直走/"
          "贴绳原地抓 S1-S4/29a V5 贴面/37 落地范围+离沿起跳")


def _patrol_selftest():
    from types import SimpleNamespace
    from fullmap_graph import PlatformEdge

    def expect(condition, message):
        if not condition:
            raise AssertionError(message)

    edge = PlatformEdge(1, 2, "JUMP_RIGHT", 1.0, takeoff_x=0.0,
                        takeoff_y=100.0, landing_x=50.0, target_y=100.0)
    nodes = {
        1: SimpleNamespace(x_min=-50.0, x_max=50.0, y=100.0),
        2: SimpleNamespace(x_min=20.0, x_max=120.0, y=100.0),
    }
    graph = SimpleNamespace(nodes=nodes, find_path=lambda a, b, edge_penalty_fn=None:
                            [edge] if (a, b) == (1, 2) else [])

    class PatrolMotion:
        def __init__(self, ok=True, evidence=None, interrupted=False):
            self.ok = ok
            self.evidence = dict(evidence or {})
            self.last_walk_priority_interrupted = False
            self.interrupted = interrupted
            self.executions = 0
            self.micro_calls = 0
            self.force_calls = 0
            self.walk_targets = []
            self.last_execution = {}

        def execute_edge(self, *args, **kwargs):
            self.executions += 1
            self.last_walk_priority_interrupted = self.interrupted
            self.last_execution = dict(self.evidence)
            self.last_execution["ok"] = self.ok
            return self.ok

        def walk_to_x(self, *args, **kwargs):
            self.walk_targets.append(float(args[0]))
            self.last_walk_priority_interrupted = False
            return True

        def micro_unstuck(self, *args, **kwargs):
            self.micro_calls += 1
            self.micro_dirs = list(getattr(self, "micro_dirs", [])) + [args[0] if args else None]

        def force_drop_to_bottom(self):
            self.force_calls += 1
            return 1

    def observation(pid, y=55.0, on_rope=False):
        return {"platform_id": pid, "world_pos": (50.0, y), "on_rope": on_rope}

    # 成功链：八阶段中的七个正常阶段按序留痕，VERIFY 接受目标+Y+跳跃证据。
    clock = _FakeClock()
    logs = []
    motion = PatrolMotion(evidence={"landing_seen": True, "dx": 50.0, "dy": 0.0})
    fsm = PlatformPatrolFSM(graph, motion, log=logs.append, clock=clock.clock,
                            dwell_sampler=lambda: 0.5, get_explicit_target=lambda: 2)
    expect(fsm.tick(observation(1)) == PatrolPhase.VERIFY and motion.executions == 1,
           "OBSERVE→PLAN→EXECUTE→VERIFY 未接通")
    # 链式推进（#1）：VERIFY 通过当拍继续 ARRIVED（留痕/朝向）→ 驻留采样 → POSITIONING。
    expect(fsm.tick(observation(2)) == PatrolPhase.POSITIONING,
           "目标平台/Y/动作证据齐全却未 ARRIVED→POSITIONING")
    expect(fsm._arrive_dir == 1, "ARRIVED 应记录水平到达朝向 +1")
    expect(fsm.tick(observation(2)) == PatrolPhase.DWELLING,
           "POSITIONING 后未进入 DWELLING")
    clock.sleep(0.6)
    expect(fsm.tick(observation(2)) == PatrolPhase.DWELLING,
           "显式目标到位后不应自动离台")
    phases = {line.split()[1].split("·")[0].strip() for line in logs
              if line.startswith("[全图·阶段]")}
    expect({"OBSERVE", "PLAN", "EXECUTE", "VERIFY", "ARRIVED",
            "POSITIONING", "DWELLING"}.issubset(phases),
           "正常阶段日志不完整：%r" % phases)

    # 驻留=0（默认 fullmap_dwell_s=(0,0)）：ARRIVED 后不进 POSITIONING/DWELLING，
    # 链式推进当拍直接选下一平台并执行下一段（#1：VERIFY 通过→ARRIVED→OBSERVE→PLAN→EXECUTE）。
    back_edge = PlatformEdge(2, 1, "JUMP_LEFT", 1.0, takeoff_x=100.0,
                             takeoff_y=100.0, landing_x=0.0, target_y=100.0)
    graph_z = SimpleNamespace(
        nodes=nodes,
        find_path=lambda a, b, edge_penalty_fn=None: (
            [edge] if (a, b) == (1, 2) else (
                [back_edge] if (a, b) == (2, 1) else [])))
    clock_z = _FakeClock()
    motion_z = PatrolMotion(evidence={"landing_seen": True, "dx": 50.0, "dy": 0.0})
    logs_z = []
    fsm_z = PlatformPatrolFSM(graph_z, motion_z, log=logs_z.append, clock=clock_z.clock,
                              dwell_sampler=lambda: 0.0)
    fsm_z.tick(observation(1))
    expect(fsm_z.tick(observation(2)) == PatrolPhase.VERIFY
           and motion_z.executions == 2,
           "驻留0：VERIFY 通过后应同拍链式 ARRIVED→OBSERVE→PLAN→EXECUTE 下一平台")
    expect(fsm_z.target_pid == 1 and 2 in fsm_z.visited,
           "驻留0：应选下一未访问平台 P1")
    phases_z = {line.split()[1].split("·")[0].strip() for line in logs_z
                if line.startswith("[全图·阶段]")}
    expect("POSITIONING" not in phases_z and "DWELLING" not in phases_z,
           "驻留=0 时不应走 POSITIONING/DWELLING：%r" % phases_z)

    # A+B 驻留点拟人化：默认 center 不变；arrival_bias 走 A 偏置 / B 前瞻 /
    # 去重换位 / 危险区避让 / 窄台兜底。
    nodes_dwell = {
        2: SimpleNamespace(x_min=0.0, x_max=300.0, y=100.0),
        3: SimpleNamespace(x_min=400.0, x_max=500.0, y=100.0),
    }
    edge_ab = PlatformEdge(2, 3, "JUMP_RIGHT", 1.0, trigger_x=260.0,
                           takeoff_x=260.0, landing_x=410.0, target_y=100.0)
    hazard_edges = [
        PlatformEdge(2, 3, "DOWN_JUMP", 0.2, trigger_x=40.0, target_y=200.0),
        PlatformEdge(2, 3, "PORTAL", 0.0, trigger_x=150.0),
    ]
    ladder_ab = SimpleNamespace(x=245.0, bottom_platform_id=2, top_platform_id=3)
    graph_ab = SimpleNamespace(
        nodes=nodes_dwell, ladders=[ladder_ab], edges=hazard_edges,
        find_path=lambda a, b, edge_penalty_fn=None:
        [edge_ab] if (a, b) == (2, 3) else [])

    def make_ab_fsm(motion_ab, explicit, seq):
        it_ab = iter(seq)

        def _rng(lo, hi):
            return min(max(float(next(it_ab)), lo), hi)

        fsm_ab = PlatformPatrolFSM(
            graph_ab, motion_ab, clock=_FakeClock().clock,
            dwell_sampler=lambda: 0.5, get_explicit_target=explicit,
            dwell_point_mode="arrival_bias", dwell_stay_prob=0.0, dwell_rng=_rng)
        fsm_ab.current_pid = 2
        return fsm_ab

    # 默认 center 模式：仍走平台几何中心 150。
    motion_dc = PatrolMotion()
    fsm_dc = PlatformPatrolFSM(graph_ab, motion_dc, clock=_FakeClock().clock,
                               dwell_sampler=lambda: 0.5)
    fsm_dc.current_pid = 2
    fsm_dc.observation = {"platform_id": 2, "world_pos": (80.0, 55.0)}
    fsm_dc._position()
    expect(motion_dc.walk_targets == [150.0],
           "默认 center 驻留点应为平台中心 150，实际 %r" % motion_dc.walk_targets)
    expect(PlatformPatrolFSM(graph_ab, PatrolMotion(), dwell_point_mode="bad").dwell_point_mode
           == "center", "非法驻留点模式应退回 center")

    # A：无前瞻，按到达朝向 +1 小步偏置 25px → 80+25=105。
    motion_a = PatrolMotion()
    fsm_a = make_ab_fsm(motion_a, lambda: 2, [25.0])
    fsm_a.observation = {"platform_id": 2, "world_pos": (80.0, 55.0), "vx": 40.0}
    fsm_a._position()
    expect(len(motion_a.walk_targets) == 1
           and abs(motion_a.walk_targets[0] - 105.0) < 1e-6,
           "A 到达偏置应到 80+25=105，实际 %r" % motion_a.walk_targets)

    # B：下一动作锚点 260 在前方，留余量 30px → 260-30=230；再避让梯绳 245 → 227。
    motion_b = PatrolMotion()
    fsm_b = make_ab_fsm(motion_b, lambda: None, [30.0])
    fsm_b.visited = {2}
    fsm_b.observation = {"platform_id": 2, "world_pos": (80.0, 55.0), "vx": 40.0}
    fsm_b._position()
    expect(len(motion_b.walk_targets) == 1
           and abs(motion_b.walk_targets[0] - 227.0) < 1e-6,
           "B 前瞻站位应停在 260-30=230 并避让梯绳到 227，实际 %r" % motion_b.walk_targets)

    # B 反面：下一动作在身后（锚点 20 < 到达点，到达朝向 +1）→ 不折返，仍走 A 小步 105。
    edge_back = PlatformEdge(2, 3, "JUMP_LEFT", 1.0, trigger_x=20.0,
                             takeoff_x=20.0, landing_x=10.0, target_y=100.0)
    graph_back = SimpleNamespace(
        nodes=nodes_dwell, ladders=[], edges=[],
        find_path=lambda a, b, edge_penalty_fn=None:
        [edge_back] if (a, b) == (2, 3) else [])
    motion_bk = PatrolMotion()
    it_bk = iter([25.0])
    fsm_bk = PlatformPatrolFSM(
        graph_back, motion_bk, clock=_FakeClock().clock,
        dwell_sampler=lambda: 0.5, get_explicit_target=lambda: None,
        dwell_point_mode="arrival_bias",
        dwell_rng=lambda lo, hi: min(max(float(next(it_bk)), lo), hi))
    fsm_bk.current_pid = 2
    fsm_bk.visited = {2}
    fsm_bk.observation = {"platform_id": 2, "world_pos": (80.0, 55.0), "vx": 40.0}
    fsm_bk._position()
    expect(abs(motion_bk.walk_targets[-1] - 105.0) < 1e-6,
           "下一动作在身后不应折返，仍应走 A 小步 105，实际 %r" % motion_bk.walk_targets)

    # 去重：同平台第二次驻留时前 4 次同侧采样都离上次 <20px，换到另一侧采样落到 65。
    motion_dd = PatrolMotion()
    fsm_dd = make_ab_fsm(motion_dd, lambda: 2, [25.0, 20.0, 30.0, 35.0, 18.0, 15.0])
    fsm_dd.observation = {"platform_id": 2, "world_pos": (80.0, 55.0), "vx": 40.0}
    fsm_dd._position()
    fsm_dd._position()
    expect(len(motion_dd.walk_targets) == 2
           and abs(motion_dd.walk_targets[0] - 105.0) < 1e-6
           and abs(motion_dd.walk_targets[1] - 65.0) < 1e-6,
           "重复访问应换到另一侧（105→65），实际 %r" % motion_dd.walk_targets)

    # 危险区避让：135+15=150 正好压在传送门锚点上 → 推到 150-18=132。
    motion_dg = PatrolMotion()
    fsm_dg = make_ab_fsm(motion_dg, lambda: 2, [15.0])
    fsm_dg.observation = {"platform_id": 2, "world_pos": (135.0, 55.0), "vx": 40.0}
    fsm_dg._position()
    expect(len(motion_dg.walk_targets) == 1
           and abs(motion_dg.walk_targets[0] - 132.0) < 1e-6,
           "危险区应把 150 推到 132，实际 %r" % motion_dg.walk_targets)

    # 窄台兜底：安全区宽度不足 8px → 退化平台中心 20。
    narrow_node = SimpleNamespace(x_min=0.0, x_max=40.0, y=100.0)
    expect(abs(fsm_a._dwell_target_x(7, narrow_node) - 20.0) < 1e-6,
           "窄台应退化到平台中心 20")

    # A+ 原地驻留：无前瞻且 stay 采样 0.1<0.3 命中 → 直接驻留到达点 80，不挪步。
    motion_st = PatrolMotion()
    it_st = iter([0.1])
    fsm_st = PlatformPatrolFSM(
        graph_back, motion_st, clock=_FakeClock().clock,
        dwell_sampler=lambda: 0.5, get_explicit_target=lambda: None,
        dwell_point_mode="arrival_bias", dwell_stay_prob=0.3,
        dwell_rng=lambda lo, hi: min(max(float(next(it_st)), lo), hi))
    fsm_st.current_pid = 2
    fsm_st.visited = {2}
    fsm_st.observation = {"platform_id": 2, "world_pos": (80.0, 55.0), "vx": 40.0}
    fsm_st._position()
    expect(motion_st.walk_targets == [80.0],
           "原地驻留概率命中时应直接驻留到达点 80，实际 %r" % motion_st.walk_targets)
    # stay 采样 0.9>=0.3 未命中 → 仍走 A 小步 105（序列 [0.9, 25.0]）。
    motion_st2 = PatrolMotion()
    it_st2 = iter([0.9, 25.0])
    fsm_st2 = PlatformPatrolFSM(
        graph_back, motion_st2, clock=_FakeClock().clock,
        dwell_sampler=lambda: 0.5, get_explicit_target=lambda: None,
        dwell_point_mode="arrival_bias", dwell_stay_prob=0.3,
        dwell_rng=lambda lo, hi: min(max(float(next(it_st2)), lo), hi))
    fsm_st2.current_pid = 2
    fsm_st2.visited = {2}
    fsm_st2.observation = {"platform_id": 2, "world_pos": (80.0, 55.0), "vx": 40.0}
    fsm_st2._position()
    expect(len(motion_st2.walk_targets) == 1
           and abs(motion_st2.walk_targets[0] - 105.0) < 1e-6,
           "原地驻留概率未命中时应走 A 小步 105，实际 %r" % motion_st2.walk_targets)

    # 白名单单平台：_peek_next_edge 不应退回全图候选（真实 _plan 是原地驻留复检勾选）。
    whitelist_nodes = {2: SimpleNamespace(x_min=0.0, x_max=300.0, y=100.0)}
    graph_wl = SimpleNamespace(
        nodes=whitelist_nodes, ladders=[], edges=[],
        find_path=lambda a, b, edge_penalty_fn=None: [])
    fsm_wl = PlatformPatrolFSM(
        graph_wl, PatrolMotion(), clock=_FakeClock().clock,
        get_target_pids=lambda: [2])
    fsm_wl.current_pid = 2
    expect(fsm_wl._peek_next_edge(2) is None,
           "白名单仅当前平台时 _peek_next_edge 应返回 None（不回退全图前瞻）")

    # 下跳只有目标平台/Y、没有下落证据时，0.3s 后必须失败并进 RECOVER。
    down_edge = PlatformEdge(1, 2, "DOWN_JUMP", 0.18, target_y=150.0)
    down_graph = SimpleNamespace(nodes=nodes, find_path=lambda a, b, edge_penalty_fn=None:
                                 [down_edge])
    clock = _FakeClock()
    motion = PatrolMotion(evidence={"landing_seen": False, "drop_seen": False,
                                    "dx": 0.0, "dy": 0.0})
    fsm = PlatformPatrolFSM(down_graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))
    clock.sleep(0.31)
    expect(fsm.tick(observation(2, y=105.0)) == PatrolPhase.RECOVER
           and len(fsm.failures) == 1,
           "VERIFY 只认平台/Y、漏掉下跳动作证据")
    clock.sleep(0.31)
    expect(fsm.tick(observation(2, y=105.0)) == PatrolPhase.OBSERVE,
           "RECOVER 后未回到最新位置重算入口")

    # 执行器 False 不静默等 3.5s；VERIFY 窗口仍按 0.2~0.4s 参数化。
    clock = _FakeClock()
    motion = PatrolMotion(ok=False)
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock, verify_window=0.2,
                            get_explicit_target=lambda: 2)
    expect(fsm.tick(observation(1)) == PatrolPhase.VERIFY,
           "execute_ok=False 未留下 VERIFY 证据")
    clock.sleep(0.21)
    expect(fsm.tick(observation(1)) == PatrolPhase.RECOVER,
           "执行失败未在 VERIFY 窗口进入 RECOVER")
    expect(PlatformPatrolFSM(graph, motion, verify_window=0.01).verify_window == 0.2
           and PlatformPatrolFSM(graph, motion, verify_window=2).verify_window == 0.4,
           "VERIFY 参数未夹紧到 0.2~0.4s")

    # 攻击优先中断直接回到 OBSERVE，不增加边失败，不进入恢复死循环。
    motion = PatrolMotion(ok=False, interrupted=True)
    fsm = PlatformPatrolFSM(graph, motion, clock=_FakeClock().clock,
                            get_explicit_target=lambda: 2)
    expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE and not fsm.failures,
           "攻击中断被误记为动作边失败")
    # P4：首次失败安全位重试 → 同边第二次拓扑绕行 → 第三次强制重置。
    _orig_edge_block_s = _fm.EDGE_BLOCK_S
    _fm.EDGE_BLOCK_S = 30.0
    try:
        clock = _FakeClock()
        motion = PatrolMotion(ok=False)
        graph.find_path = lambda a, b, edge_penalty_fn=None: [edge]
        fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                                get_explicit_target=lambda: 2)
        fsm.tick(observation(1))
        clock.sleep(0.31)
        expect(fsm.tick(observation(1)) == PatrolPhase.RECOVER, "首次失败未进 RECOVER")
        expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE
               and motion.micro_calls == 1 and len(motion.walk_targets) == 1
               and abs(motion.walk_targets[0] - 0.0) <= 5.0 + 1e-6,
               "第一级未执行微动作 + takeoff 安全位重试（#15 安全位 ±5px 抖动）")
        expect(motion.micro_dirs and motion.micro_dirs[0] in (KEY_LEFT, KEY_RIGHT),
               "#15 恢复微动作应带朝平台中心的安全方向")
        fsm.tick(observation(1))
        clock.sleep(0.31)
        fsm.tick(observation(1))
        expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE
               and fsm.recovery_level == 2 and motion.micro_calls == 1
               and fsm._penalty(edge) == 1e6,
               "同边失败>=2 未升级第二级（A3：第二次失败即拉黑该边）")
        graph.find_path = lambda a, b, edge_penalty_fn=None: []
        fsm.tick(observation(1))
        expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE
               and motion.force_calls == 1 and fsm.failures
               and fsm.edge_block_until and fsm._penalty(edge) >= 1e6,
               "备用路径仍失败后未执行第三级强制重置（并拉黑反复失败的边）")
    finally:
        _fm.EDGE_BLOCK_S = _orig_edge_block_s

    # V5：意外平台立即 RECOVER，下一拍按第一级重算（不再强抬到第二级），且不做源台微动作。
    clock = _FakeClock()
    motion = PatrolMotion(ok=False, evidence={"unexpected_platform": 3})
    graph.find_path = lambda a, b, edge_penalty_fn=None: [edge]
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))
    expect(fsm.tick(observation(3)) == PatrolPhase.RECOVER,
           "意外平台未在 VERIFY 当帧被截获")
    expect(fsm.tick(observation(3)) == PatrolPhase.OBSERVE
           and fsm.recovery_level == 1 and motion.micro_calls == 0,
           "掉层后仍等待超时或错误执行源台第一级微动作")

    # 29a：意外平台必须「贴面」才算掉层——下落途中 y 不贴面的误归不算 V5。
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, evidence={"landing_seen": True, "dx": 50.0, "dy": 50.0})
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))                               # VERIFY
    obs_fall = {"platform_id": 3, "world_pos": (1047.0, 186.0),
                "snapped_pos": (1047.0, 110.0)}             # 差 76px：下落途中误归
    expect(fsm.tick(obs_fall) == PatrolPhase.VERIFY,
           "29a：下落途中不贴面的意外平台不应立即判 V5")
    # 贴面的意外平台仍立即 V5
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, evidence={"landing_seen": True, "dx": 50.0, "dy": 50.0})
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))
    obs_land = {"platform_id": 3, "world_pos": (1047.0, 350.0),
                "snapped_pos": (1047.0, 350.0)}
    expect(fsm.tick(obs_land) == PatrolPhase.RECOVER,
           "29a：贴面的意外平台应仍立即 V5")

    # 29b：攻击优先中断后加冷却——不会同秒 PLAN→EXECUTE 反复瞬断。
    # （interrupt_observe_s 给极小值(0.01)时仍由 0.35s 冷却下限兜底；
    #   2026-12-20：配置为 (0,0) 表示完全不等观察/冷却，见下。）
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, interrupted=True)
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2,
                            interrupt_observe_s=(0.01, 0.01))
    expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE and motion.executions == 1
           and not fsm.failures,
           "29b：中断后应回 OBSERVE 且不计边失败")
    expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE and motion.executions == 1,
           "29b：冷却期内不应立刻重新 PLAN/EXECUTE（风暴）")
    clock.sleep(0.36)
    fsm.tick(observation(1))
    expect(motion.executions == 2, "29b：冷却结束后应恢复重试")
    # 2026-12-20：(0,0) 观察/冷却全部去掉 → 中断后下一拍立刻可重算
    clock0 = _FakeClock()
    motion0 = PatrolMotion(ok=True, interrupted=True)
    fsm0 = PlatformPatrolFSM(graph, motion0, clock=clock0.clock,
                             get_explicit_target=lambda: 2,
                             interrupt_observe_s=(0.0, 0.0))
    fsm0.tick(observation(1))
    fsm0.tick(observation(1))
    expect(motion0.executions == 2,
           "中断观察=(0,0)：下一拍应立刻重新执行（不等观察/冷却）")

    # 拟人化观察停顿（默认 (1.2,2.2)s，取 1.2 压缩时间预算防触发 3.5s 停滞判定）：
    # 中断后 0.5s 仍不重算；超过停顿时长后恢复。
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, interrupted=True)
    it_obs = iter([1.2, 1.2, 1.2, 1.2, 1.2])
    fsm = PlatformPatrolFSM(
        graph, motion, clock=clock.clock, get_explicit_target=lambda: 2,
        dwell_rng=lambda lo, hi: min(max(float(next(it_obs)), lo), hi))
    expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE and motion.executions == 1,
           "观察停顿：中断后应回 OBSERVE")
    clock.sleep(0.5)
    expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE and motion.executions == 1,
           "观察停顿：0.5s 不应立刻重新 PLAN（停顿=1.2s）")
    clock.sleep(0.8)      # 累计 1.3s > 1.2s 停顿
    fsm.tick(observation(1))
    expect(motion.executions == 2, "观察停顿：超过停顿时长后应恢复重试")
    # note_combat_end：战斗接管结束也按同一观察停顿延迟重算。
    fsm.note_combat_end()
    clock.sleep(0.5)
    fsm.tick(observation(1))
    expect(motion.executions == 2, "note_combat_end：0.5s 内不应重新 PLAN")
    clock.sleep(0.8)      # 累计 1.3s > 1.2s 停顿
    fsm.tick(observation(1))
    expect(motion.executions == 3, "note_combat_end：观察结束后应恢复重试")

    # 2026-12-21：战斗接管暂停 VERIFY 计时 + 抓绳(rope_seen) 被接管干扰不算失败（不移出平台）。
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, evidence={"rope_seen": True})
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))                       # PLAN→EXECUTE→VERIFY
    expect(fsm.phase == PatrolPhase.VERIFY, "combat pause：未进入 VERIFY")
    fsm.note_combat_start()
    clock.sleep(5.0)                               # 模拟战斗接管 5s（角色被带走/掉回 P1）
    fsm.note_combat_end()
    expect(fsm.tick(observation(1)) == PatrolPhase.VERIFY and not fsm.failures,
           "combat pause：接管结束当拍不应立刻判 VERIFY 失败（计时应被暂停）")
    clock.sleep(0.35 + VERIFY_LANDING_EXTEND_S)
    expect(fsm.tick(observation(1)) == PatrolPhase.OBSERVE and not fsm.failures
           and not fsm.node_failures and not fsm.dynamic_nodes,
           "combat exempt：rope_seen + 接管干扰回原台应不计失败、不移出平台")

    # 31a：当前平台未知（pid=None）不算失败——先等归属不升恢复；连续 3s 未知才兜底恢复。
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, evidence={"landing_seen": True, "dx": 50.0, "dy": 0.0})
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    obs_none = {"platform_id": None, "world_pos": (50.0, 55.0)}
    expect(fsm.tick(obs_none) == PatrolPhase.OBSERVE and motion.executions == 0
           and fsm.recovery_level == 0 and not fsm.failures,
           "31a：当前平台未知时应等待归属，不 PLAN/EXECUTE、不升恢复")
    clock.sleep(PID_UNKNOWN_WAIT_S + 0.01)  # 快速重试：等一轮 PID_UNKNOWN_WAIT_S 后归属恢复
    expect(fsm.tick(observation(1)) == PatrolPhase.VERIFY and motion.executions == 1,
           "31a：等待归属后拿到合法平台应继续执行")
    clock2 = _FakeClock()
    motion2 = PatrolMotion(ok=True)
    fsm2 = PlatformPatrolFSM(graph, motion2, clock=clock2.clock,
                             get_explicit_target=lambda: 2)
    for _i in range(4):
        fsm2.tick({"platform_id": None, "world_pos": (50.0 + 25.0 * _i, 55.0)})
        clock2.sleep(1.01)
    expect(fsm2.phase == PatrolPhase.RECOVER
           and "当前平台未知" in str(fsm2.recovery_reason),
           "31a：连续 3s 平台未知仍未兜底进恢复")

    # 换边归零：边 A 失败 1 次（一级）后，改走另一条边 B 首次失败仍应只走一级，不继承升级。
    clock = _FakeClock()
    motion = PatrolMotion(ok=False)
    edge_b = PlatformEdge(1, 2, "DOWN_JUMP", 1.0, takeoff_x=0.0,
                          takeoff_y=100.0, landing_x=50.0, target_y=100.0)
    g_switch = SimpleNamespace(nodes=nodes,
                               find_path=lambda a, b, edge_penalty_fn=None: [edge])
    fsm = PlatformPatrolFSM(g_switch, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))
    clock.sleep(0.31)
    fsm.tick(observation(1))                  # RECOVER 边 A 失败 1
    fsm.tick(observation(1))                  # 第一级
    expect(fsm.recovery_level == 1 and motion.micro_calls == 1,
           "首次失败后应停在一级")
    g_switch.find_path = lambda a, b, edge_penalty_fn=None: [edge_b]
    fsm.tick(observation(1))                  # 换边 B 规划
    clock.sleep(0.31)
    fsm.tick(observation(1))                  # RECOVER 边 B 失败 1
    fsm.tick(observation(1))                  # 仍应是一级
    expect(fsm.recovery_level == 1 and motion.micro_calls == 2,
           "换到新边后首次失败继承了旧的恢复等级（应归零走一级）")

    # 三级恢复减负：当前平台无下层边时跳过强制下跳；且不清空 visited 遍历进度。
    clock = _FakeClock()
    motion = PatrolMotion(ok=False)
    g_nodrop = SimpleNamespace(nodes=nodes, edges=[edge],
                               find_path=lambda a, b, edge_penalty_fn=None: [edge])
    fsm = PlatformPatrolFSM(g_nodrop, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.visited.add(7)
    fsm.tick(observation(1))
    clock.sleep(0.31)
    fsm.tick(observation(1))
    fsm.tick(observation(1))                  # 一级
    fsm.tick(observation(1))
    clock.sleep(0.31)
    fsm.tick(observation(1))
    fsm.tick(observation(1))                  # 二级
    expect(fsm.recovery_level == 2, "同边第二次失败应升二级")
    g_nodrop.find_path = lambda a, b, edge_penalty_fn=None: []
    fsm.tick(observation(1))                  # PLAN 无路径 → RECOVER
    fsm.tick(observation(1))                  # 三级
    expect(motion.force_calls == 0,
           "当前平台无下层边时不应执行强制下跳（force_drop_to_bottom）")
    expect(7 in fsm.visited,
           "三级恢复把 visited 清空了（应保留遍历进度）")

    # 巡逻观察态 3.5s/12px 卡死；驻留不计位移停滞。
    clock = _FakeClock()
    fsm = PlatformPatrolFSM(graph, PatrolMotion(), clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.stall_origin = (50.0, 55.0, 0.0)
    clock.sleep(3.6)
    expect(fsm.tick(observation(1)) == PatrolPhase.RECOVER
           and "3.5s" in fsm.recovery_reason,
           "巡逻态 3.5s/12px 停滞未判卡死")
    # BUG-11 回归：JUMP_GRAB 的 target_y 是「抓绳高度 grab_y」（实测 322.4），
    # 判 y 必须改用目标节点面 y；否则爬顶成功（y=106）会被判 y=bad。
    grab_edge = PlatformEdge(1, 2, "JUMP_GRAB", 1.0, trigger_x=50.0,
                             takeoff_x=0.0, takeoff_y=100.0, landing_x=50.0,
                             target_y=322.0, ladder_id=1, target_ladder_id=1)
    grab_graph = SimpleNamespace(
        nodes=nodes,
        find_path=lambda a, b, edge_penalty_fn=None: (
            [grab_edge] if (a, b) == (1, 2) else []))
    grab_clock = _FakeClock()
    grab_motion = PatrolMotion(evidence={"rope_seen": True, "dx": 0.0, "dy": 0.0})
    grab_fsm = PlatformPatrolFSM(grab_graph, grab_motion, log=[].append,
                                 clock=grab_clock.clock,
                                 dwell_sampler=lambda: 0.5,
                                 get_explicit_target=lambda: 2)
    expect(grab_fsm.tick(observation(1)) == PatrolPhase.VERIFY,
           "绳类边未进入 VERIFY")
    expect(grab_fsm.tick(observation(2)) == PatrolPhase.POSITIONING,
           "JUMP_GRAB 仍按 grab_y 判 y（BUG-11 回归：VERIFY 通过应链式进 ARRIVED→POSITIONING）")

    # #37：landing_seen 但 pid 仍停在源台 → VERIFY 延窗（不立刻判失败触发安全位）。
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, evidence={"landing_seen": True, "dx": 50.0, "dy": 0.0})
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))                        # VERIFY
    clock.sleep(0.31)
    expect(fsm.tick(observation(1)) == PatrolPhase.VERIFY,
           "#37：landing_seen 但 pid 未刷新到目标台时不应 0.3s 就判失败")
    expect(fsm.tick(observation(2)) == PatrolPhase.POSITIONING,
           "#37：延窗内 pid 刷新到目标台应 VERIFY 通过并链式进 POSITIONING")
    # pid 超过延窗仍停在源台 → 仍要失败恢复
    clock = _FakeClock()
    motion = PatrolMotion(ok=True, evidence={"landing_seen": True, "dx": 50.0, "dy": 0.0})
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))
    clock.sleep(0.31)
    fsm.tick(observation(1))
    clock.sleep(VERIFY_LANDING_EXTEND_S + 0.01)
    expect(fsm.tick(observation(1)) == PatrolPhase.RECOVER,
           "#37：延窗过后 pid 仍是源台应失败恢复")

    # #37：安全位——角色已在目标台（x 在目标台、不在源台）时不做微动作/拉回源台。
    clock = _FakeClock()
    motion = PatrolMotion(ok=False)
    fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock,
                            get_explicit_target=lambda: 2)
    fsm.tick(observation(1))
    clock.sleep(0.31)
    expect(fsm.tick(observation(1)) == PatrolPhase.RECOVER, "#37 前置：应进 RECOVER")
    on_target = {"platform_id": 1, "world_pos": (100.0, 55.0)}
    expect(fsm.tick(on_target) == PatrolPhase.OBSERVE
           and motion.micro_calls == 0 and not motion.walk_targets,
           "#37：已在目标台时不应做源台微动作/安全位拉回")

    # #45 勾选平台巡路：只把勾选平台当目标（路径可路过未勾选平台），勾选全到过算一圈。
    nodes3 = {
        1: SimpleNamespace(x_min=-50.0, x_max=50.0, y=100.0),
        2: SimpleNamespace(x_min=20.0, x_max=120.0, y=100.0),
        3: SimpleNamespace(x_min=150.0, x_max=250.0, y=100.0),
    }
    e12 = PlatformEdge(1, 2, "WALK_RIGHT", 1.0, takeoff_x=0.0,
                       takeoff_y=100.0, landing_x=50.0, target_y=100.0)
    e23 = PlatformEdge(2, 3, "WALK_RIGHT", 1.0, takeoff_x=70.0,
                       takeoff_y=100.0, landing_x=200.0, target_y=100.0)
    paths3 = {(1, 2): [e12], (2, 3): [e23], (1, 3): [e12, e23],
              (2, 1): [e12], (3, 2): [e23], (3, 1): [e23, e12]}
    graph3 = SimpleNamespace(
        nodes=nodes3,
        find_path=lambda a, b, edge_penalty_fn=None:
        list(paths3.get((int(a), int(b)), [])))

    clock = _FakeClock()
    logs = []
    picked = {1, 3}
    motion = PatrolMotion(evidence={"landing_seen": True, "dx": 50.0, "dy": 0.0})
    fsm = PlatformPatrolFSM(graph3, motion, log=logs.append, clock=clock.clock,
                            dwell_sampler=lambda: 0.0,
                            get_target_pids=lambda: picked)
    fsm._observe(observation(1))
    fsm._plan()
    expect(fsm.target_pid == 3,
           "#45：勾选 {1,3} 时应跳过未勾选的 P2，实际 target=%r" % (fsm.target_pid,))
    fsm.visited.update({1, 3})
    fsm.target_pid = None
    logs.clear()
    fsm._plan()
    expect(fsm.target_pid == 3 and any("勾选平台遍历完成" in l for l in logs),
           "#45：勾选平台全到过后应清空重巡并记录「勾选平台遍历完成」")

    logs.clear()
    fsm_stay = PlatformPatrolFSM(graph3, motion, log=logs.append,
                                 clock=_FakeClock().clock, dwell_sampler=lambda: 0.0,
                                 get_target_pids=lambda: {1})
    fsm_stay._observe(observation(1))
    fsm_stay.visited.add(1)
    fsm_stay._plan()
    expect(fsm_stay.phase == PatrolPhase.DWELLING
           and any("原地驻留" in l for l in logs),
           "#45：只勾当前台时应在原地驻留，而不是进恢复")

    bad_graph = SimpleNamespace(
        nodes=nodes3,
        find_path=lambda a, b, edge_penalty_fn=None:
        ([e12] if (int(a), int(b)) == (1, 2) else []))
    logs.clear()
    fsm_bad = PlatformPatrolFSM(bad_graph, motion, log=logs.append,
                                clock=_FakeClock().clock, dwell_sampler=lambda: 0.0,
                                get_target_pids=lambda: {3})
    fsm_bad._observe(observation(1))
    fsm_bad._plan()
    expect(fsm_bad.target_pid == 2 and any("勾选平台均不可达" in l for l in logs),
           "#45：勾选平台不可达时应告警并临时退回全图（选 P2）")

    fsm_all = PlatformPatrolFSM(graph3, motion, clock=_FakeClock().clock,
                                dwell_sampler=lambda: 0.0, get_target_pids=lambda: [],
                                target_rng=lambda lo, hi: lo)   # #18：固定取最优候选，保持断言确定
    fsm_all._observe(observation(1))
    fsm_all.visited.add(1)
    fsm_all._plan()
    expect(fsm_all.target_pid == 2,
           "#45：未勾选（空列表）应保持全图巡路（选 P2），实际 %r" % (fsm_all.target_pid,))

    # #18：前 3 名按 3/2/1 权重加权随机——注入 target_rng 验证分档选择。
    # 候选 P2(1 边) 排第一权重 3、P3(2 边) 排第二权重 2，总权重 5。
    def _ranked_pick(u):
        fsm_r = PlatformPatrolFSM(graph3, PatrolMotion(), clock=_FakeClock().clock,
                                  target_rng=lambda lo, hi: u)
        fsm_r._observe(observation(1))
        return fsm_r._best_target(1, [2, 3])

    _p_lo = _ranked_pick(0.0)
    _p_hi = _ranked_pick(4.9)
    _p_mid = _ranked_pick(3.5)
    expect(_p_lo and _p_lo[1] == 2 and _p_hi and _p_hi[1] == 3
           and _p_mid and _p_mid[1] == 3,
           "#18 前 3 名加权随机：u≤3 应选第一候选 P2、u>3 应落到第二候选 P3")

    print("[self-test] PlatformPatrolFSM 33 组断言全绿：八阶段/五步观测/"
          "0.3s VERIFY/目标Y/绳类 y 口径/动作证据/三级恢复/安全位/掉层即算/攻击中断/驻留0直接遍历/"
          "换边归零/三级不减 visited 无下层边跳过强制下跳/29a V5 贴面/29b 中断冷却/31a 未知等待/"
          "37 VERIFY 延窗+目标台不拉回/45 勾选平台巡路/"
          "驻留点A+B（到达偏置/前瞻/不折返/去重换位/危险区避让/窄台兜底/原地驻留概率/白名单单台不前瞻）/"
          "中断观察停顿+战斗结束观察（防抽搐式折返）")


if __name__ == "__main__":
    _selftest()
    _patrol_selftest()
