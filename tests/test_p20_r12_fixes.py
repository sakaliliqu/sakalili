"""Regression tests for 101030101 P20 dead-end/float bug and R12 rope early-stop fixes."""
import os
import sys
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLES = os.path.join(ROOT, "examples")
if EXAMPLES not in sys.path:
    sys.path.insert(0, EXAMPLES)

import fullmap_graph as fg
import fullmap_motion as fm
from fullmap_motion_selftest import MockDriver, _FakeClock
from fullmap_patrol_fsm import PatrolPhase, PlatformPatrolFSM


def _build_p20_bridge_map():
    """Minimal synthetic map matching 101030101 P20/P25/P26/P15/L14 geometry."""
    return {
        "map_id": "test_p20_bridge",
        "footholds": [
            {"x1": 564, "y1": -29, "x2": 785, "y2": -29},    # upper (P15-like)
            {"x1": 484, "y1": 186, "x2": 661, "y2": 186},    # bridge (P20)
            {"x1": 13, "y1": 210, "x2": 523, "y2": 210},     # lower-left (P25, dy=24)
            {"x1": 632, "y1": 211, "x2": 871, "y2": 211},    # lower-right (P26, dy=25)
        ],
        "ladders": [
            {"id": 14, "x": 711, "y1": -20, "y2": 192, "is_ladder": False},
        ],
        "portals": [],
    }


def _build_r12_seam_map():
    """Minimal synthetic map matching 101030101 R12 / P32 / P34 / P42 geometry."""
    return {
        "map_id": "test_r12_seam",
        "footholds": [
            {"x1": -514, "y1": 460, "x2": -230, "y2": 456},  # P32 (top of R12)
            {"x1": -607, "y1": 478, "x2": -514, "y2": 460},  # P34 (seam neighbor at x=-514)
            {"x1": -720, "y1": 765, "x2": -90, "y2": 765},   # P42 (bottom)
        ],
        "ladders": [
            {"id": 12, "x": -513, "y1": 461, "y2": 711, "is_ladder": False},
        ],
        "portals": [],
    }


class TestP20AndR12Fixes(unittest.TestCase):
    def test_low_step_down_generates_walk_drop_edges_and_bumps_rules_version(self):
        self.assertGreaterEqual(fg.TOPOLOGY_RULES_VERSION, 9)
        g = fg.PlatformGraphBuilder(merge_short_platforms=False).build(
            _build_p20_bridge_map()
        )
        p20 = next(n for n in g.nodes.values() if n.x_min == 484 and n.x_max == 661)
        p25 = next(n for n in g.nodes.values() if n.x_min == 13 and n.x_max == 523)
        p26 = next(n for n in g.nodes.values() if n.x_min == 632 and n.x_max == 871)

        outs = [e for e in g.edges if e.from_id == p20.id]
        left_drop = [
            e for e in outs if e.to_id == p25.id and e.action == fg.ACT_WALK_LEFT_DROP
        ]
        right_drop = [
            e for e in outs if e.to_id == p26.id and e.action == fg.ACT_WALK_RIGHT_DROP
        ]
        down_jumps = [e for e in outs if e.action == fg.ACT_DOWN_JUMP]

        self.assertTrue(left_drop, "P20 -> P25 (dy=24) 应生成 WALK_LEFT_DROP")
        self.assertTrue(right_drop, "P20 -> P26 (dy=25) 应生成 WALK_RIGHT_DROP")
        self.assertFalse(down_jumps, "dy<35 不应生成 DOWN_JUMP")

    def test_walk_off_drop_holds_direction_when_exit_equals_landing(self):
        """exit_x == landing_x (release_after == 0) must still step past ledge before releasing."""
        drv = MockDriver()
        clock = _FakeClock()
        # Start on P20 at x=485 (within tolerance=6 of exit_x=480, still on ledge x_min=484)
        pos = [485.0, 141.0]

        def get_pos():
            if fm.KEY_LEFT in drv.pressed:
                pos[0] -= 3.0
            if pos[0] <= 484.0:
                pos[1] = min(166.0, pos[1] + 10.0)
            return (pos[0], pos[1])

        mc = fm.MotionController(
            drv, get_pos, sleep=clock.sleep, clock=clock.clock, log=lambda *_: None
        )
        edge = fg.PlatformEdge(
            from_id=20, to_id=25, action=fg.ACT_WALK_LEFT_DROP, cost=0.6,
            trigger_x=480.0, takeoff_x=480.0, takeoff_y=186.0,
            landing_x=480.0, target_y=211.0,
        )
        ok = mc.execute_edge(edge)
        self.assertTrue(ok, "紧贴台沿直接走落（exit_x==landing_x）应成功落到下层")
        self.assertNotIn(fm.KEY_LEFT, drv.pressed, "落稳后应释放方向键")
        self.assertLessEqual(pos[0], 484.0, "应真正走出台沿")
        self.assertGreaterEqual(pos[1], 150.0, "应产生下落位移")
        self.assertTrue(mc.last_execution.get("drop_seen"), "成功走落应记录 drop_seen 证据")

    def test_jump_grab_accepts_float_boundary_solution(self):
        """Reproduces P20->L14 grab_t=0.7200000000000004 > 0.7200000000000001."""
        drv = MockDriver()
        clock = _FakeClock()
        walked = []
        mc = fm.MotionController(
            drv, lambda: (555.8, 141.0), sleep=clock.sleep, clock=clock.clock,
            log=lambda *_: None,
        )
        sol = mc._solve_takeoff_live(
            555.8, 186.0, 711.0, -20.0, 192.0, bounds=(484.0, 661.0)
        )
        self.assertIsNotNone(sol)
        self.assertGreater(
            sol[1], fm.JUMP_GRAB_MAX_AIR_S + fm.JUMP_TAKEOFF_DELAY_S,
            "确认复现 IEEE-754 边界超出（0.72 + ~3.3e-16）",
        )

        # Stub walk_to_x to verify jump_grab reaches walk_to_x instead of failing at L2322
        def fake_walk(tx, **kw):
            walked.append(float(tx))
            return False  # stop after verifying we passed the grab_t guard

        mc.walk_to_x = fake_walk
        edge = fg.PlatformEdge(
            from_id=20, to_id=15, action=fg.ACT_JUMP_GRAB, cost=4.4,
            trigger_x=711.0, takeoff_x=None, takeoff_x_range=(649.0, 651.0),
            takeoff_y=186.0, landing_x=711.0, target_y=165.3,
            ladder_id=14, is_rope=True, rope_y_top=-20.0, rope_y_bot=192.0,
            grab_t=0.515,
        )
        mc.jump_grab(edge, from_bounds=(484.0, 661.0), to_bounds=(564.0, 785.0), from_y=186.0)
        self.assertEqual(len(walked), 1, "不应在 grab_t 浮点误差处静默返回，应进入 walk_to_x")

    def test_fsm_level3_nodrop_breaks_zero_key_spin_with_micro_unstuck(self):
        """1st Level-3 no-drop skips force_drop; 2nd consecutive triggers micro_unstuck."""
        clock = _FakeClock()

        class _StubMotion:
            def __init__(self):
                self.force_calls = 0
                self.micro_calls = 0
                self.last_walk_priority_interrupted = False
                self.last_execution = {"ok": False}

            def clear_cancel(self):
                pass

            def force_drop_to_bottom(self):
                self.force_calls += 1
                return 0

            def micro_unstuck(self, direction=None, force_combo=False):
                self.micro_calls += 1

        node1 = fg.PlatformNode(id=20, x_min=484, x_max=661, y=186, length=177, layer=0)
        node2 = fg.PlatformNode(id=15, x_min=564, x_max=785, y=-29, length=221, layer=1)
        edge = fg.PlatformEdge(20, 15, "JUMP_GRAB", 4.0, trigger_x=711.0)
        graph = SimpleNamespace(
            nodes={20: node1, 15: node2},
            edges=[edge],
            find_path=lambda a, b, edge_penalty_fn=None: [edge],
        )
        motion = _StubMotion()
        fsm = PlatformPatrolFSM(graph, motion, clock=clock.clock, log=lambda *_: None)
        fsm.current_pid = 20
        fsm.observation = {"world_pos": (555.8, 141.0), "platform_id": 20}
        fsm.failures[fsm._key(edge)] = 3

        # 1st Level 3 no-drop: skips force_drop, does not micro_unstuck yet
        fsm.recovery_edge = edge
        fsm.recovery_level = 2
        fsm._recover()
        self.assertEqual(motion.force_calls, 0)
        self.assertEqual(motion.micro_calls, 0)
        self.assertEqual(fsm._level3_zero_drops, 1)

        # 2nd consecutive Level 3 no-drop: breaks spin with micro_unstuck
        fsm.recovery_edge = edge
        fsm.recovery_level = 2
        fsm._recover()
        self.assertEqual(motion.force_calls, 0)
        self.assertEqual(motion.micro_calls, 1)
        self.assertEqual(fsm.recovery_level, 0)
        self.assertEqual(fsm._level3_zero_drops, 0)

    def test_r12_climb_ignores_seam_neighbor_v5_and_reaches_top(self):
        """R12 climb P42->P32 must not abort on seam neighbor P34 with rope-snapped snapped_pos."""
        g = fg.PlatformGraphBuilder(merge_short_platforms=False).build(_build_r12_seam_map())
        p32 = next(n for n in g.nodes.values() if n.x_min == -514 and n.x_max == -230)
        p34 = next(n for n in g.nodes.values() if n.x_min == -607 and n.x_max == -514)
        p42 = next(n for n in g.nodes.values() if n.x_min == -720 and n.x_max == -90)
        edge = next(
            e for e in g.edges
            if e.from_id == p42.id and e.to_id == p32.id and e.action == fg.ACT_JUMP_GRAB
        )

        drv = MockDriver()
        clock = _FakeClock()
        # Simulate quantized climb up R12: feet_y 551 -> 535 -> 519 -> 503 -> 487 -> 471 -> 455
        # Host reports platform_id=P34 and snapped_pos[1]==world_y (exact host bug!)
        state = {"wy": 506.0, "climbing": True, "pid": p34.id}

        def get_pos():
            return (-513.0, state["wy"])

        mc = fm.MotionController(
            drv, get_pos, sleep=clock.sleep, clock=clock.clock,
            get_is_climbing=lambda: state["climbing"],
            get_platform_id=lambda: state["pid"],
            get_snapped_pos=lambda: (-513.0, state["wy"]),  # rope-snapped: diff==0
            log=lambda *_: None,
        )
        mc.graph = g
        mc._active_edge = edge

        # Subcase A: even with climbing=False at feet_y=535 (wy=490), true P34 surface is 460
        # (expected_y=415), |490-415|=75 > V5_FIT_Y_TOL(30) -> must NOT fire V5
        state["wy"] = 490.0
        state["climbing"] = False
        self.assertFalse(mc._unexpected_platform(on_rope_climb=False))
        clock.sleep(0.20)
        self.assertFalse(mc._unexpected_platform(on_rope_climb=False))

        # Subcase B: full _climb_until_top while climbing=True near seam (feet_y 535..455)
        state["climbing"] = True
        seq = [490.0, 490.0, 474.0, 474.0, 458.0, 442.0, 426.0, 426.0, 426.0, 410.0]
        idx = {"i": 0}

        def climb_pos():
            i = min(idx["i"], len(seq) - 1)
            idx["i"] += 1
            state["wy"] = seq[i]
            return (-513.0, state["wy"])

        mc.get_world_pos = climb_pos
        climbed = mc._climb_until_top(fm.KEY_UP)
        self.assertTrue(climbed, "R12 爬升遇接缝 P34 不应误触 V5 中断，应爬到 P32 顶面")
        self.assertLessEqual(state["wy"] + 45.0, p32.y + 6.0)

        # Subcase C: genuine knock-off onto P34 (climbing=False, feet_y=460 -> wy=415) still triggers V5
        state["climbing"] = False
        state["wy"] = 415.0
        mc.get_world_pos = lambda: (-513.0, state["wy"])
        self.assertFalse(mc._unexpected_platform(on_rope_climb=True))  # first frame records cand
        clock.sleep(0.15)
        self.assertTrue(mc._unexpected_platform(on_rope_climb=True),
                        "真正脱离绳子落到意外平台 P34 仍应触发 V5")

    def test_r12_mid_rope_stall_guard_survives_brief_quantization_pause(self):
        """A 0.6s Y pause mid-rope while still climbing must not stop before reaching top."""
        g = fg.PlatformGraphBuilder(merge_short_platforms=False).build(_build_r12_seam_map())
        p32 = next(n for n in g.nodes.values() if n.x_min == -514 and n.x_max == -230)
        p42 = next(n for n in g.nodes.values() if n.x_min == -720 and n.x_max == -90)
        edge = next(
            e for e in g.edges
            if e.from_id == p42.id and e.to_id == p32.id and e.action == fg.ACT_JUMP_GRAB
        )
        drv = MockDriver()
        clock = _FakeClock()

        # 0.0~0.2s: climb 640->600; 0.2~0.8s (0.6s pause > CLIMB_STALL_S=0.4s): stay at 600;
        # 0.8s+: resume climbing to 410 (feet_y=455 <= 464).
        def get_pos():
            t = clock.clock()
            if t < 0.08:
                return (-513.0, 640.0)
            if t < 0.16:
                return (-513.0, 600.0)
            if t < 0.80:
                return (-513.0, 600.0)
            if t < 0.96:
                return (-513.0, 500.0)
            return (-513.0, 410.0)

        mc = fm.MotionController(
            drv, get_pos, sleep=clock.sleep, clock=clock.clock,
            get_is_climbing=lambda: True,
            log=lambda *_: None,
        )
        mc.graph = g
        mc._active_edge = edge
        ok = mc._climb_until_top(fm.KEY_UP)
        self.assertTrue(ok)
        self.assertGreaterEqual(clock.clock(), 0.96, "中段 0.6s 停滞不应在 0.4s 提早松开 Up")

    def test_fsm_verify_handles_rope_on_rope_and_top_seam_neighbor(self):
        """VERIFY ignores rope-snapped V5 while on_rope and accepts top WALK-seam neighbor cleanly."""
        g = fg.PlatformGraphBuilder(merge_short_platforms=False).build(_build_r12_seam_map())
        p32 = next(n for n in g.nodes.values() if n.x_min == -514 and n.x_max == -230)
        p34 = next(n for n in g.nodes.values() if n.x_min == -607 and n.x_max == -514)
        p42 = next(n for n in g.nodes.values() if n.x_min == -720 and n.x_max == -90)
        edge = next(
            e for e in g.edges
            if e.from_id == p42.id and e.to_id == p32.id and e.action == fg.ACT_JUMP_GRAB
        )
        clock = _FakeClock()
        motion = SimpleNamespace(clear_cancel=lambda: None, last_execution={"ok": True, "rope_seen": True})
        fsm = PlatformPatrolFSM(g, motion, clock=clock.clock, log=lambda *_: None)

        # Case 1: still on rope mid-climb, host reports pid=P34 and snapped_pos==world_pos -> no V5!
        fsm.phase = PatrolPhase.VERIFY
        fsm.current_pid = p34.id
        fsm.observation = {
            "platform_id": p34.id,
            "world_pos": (-513.0, 490.0),
            "snapped_pos": (-513.0, 490.0),
            "on_rope": True,
        }
        fsm.pending = {
            "edge": edge,
            "key": fsm._key(edge),
            "to": p32.id,
            "execute_ok": True,
            "evidence": {"ok": True, "rope_seen": True, "dy": 150.0},
            "verify_started": clock.clock(),
        }
        fsm._verify()
        self.assertEqual(fsm.phase, PatrolPhase.VERIFY, "仍在绳上时不应误判 V5 进恢复")

        # Case 2: topped out cleanly onto quantized P34 (WALK seam neighbor of P32 at x=-514)
        fsm.observation = {
            "platform_id": p34.id,
            "world_pos": (-521.0, 413.0),   # feet_y=458 (matches P32.y=458)
            "snapped_pos": (-521.0, 415.0),
            "on_rope": False,
        }
        fsm._verify()
        self.assertEqual(fsm.phase, PatrolPhase.OBSERVE,
                         "绳顶接缝落入连续相邻台面 P34 应平滑回 OBSERVE 续寻路")
        self.assertEqual(fsm.failures.get(fsm._key(edge), 0), 0,
                         "绳顶接缝落入相邻连续面不应计入边失败/拉黑")


if __name__ == "__main__":
    unittest.main()
