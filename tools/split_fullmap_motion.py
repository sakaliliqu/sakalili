"""Lossless splitter for examples/fullmap_motion.py.

Splits examples/fullmap_motion.py into:
  - examples/fullmap_motion.py (constants, MotionDriver, MotionController + re-exports)
  - examples/fullmap_patrol_fsm.py (PatrolPhase, AsyncMotionRunner, PlatformPatrolFSM)
  - examples/fullmap_motion_selftest.py (MockDriver, _FakeClock, _selftest, _patrol_selftest)
"""
from pathlib import Path


def main() -> None:
    src = Path("examples/fullmap_motion.py")
    text = src.read_text(encoding="utf-8")

    marker_fsm = "class PatrolPhase(Enum):"
    marker_test = "# ---------------- 离线自测（Mock）----------------"

    idx_fsm = text.index(marker_fsm)
    idx_test = text.index(marker_test)

    part_motion = text[:idx_fsm].rstrip() + "\n"
    part_fsm = text[idx_fsm:idx_test].rstrip() + "\n"
    part_test = text[idx_test:].rstrip() + "\n"

    # 1. examples/fullmap_patrol_fsm.py
    part_fsm_fixed = part_fsm.replace("EDGE_BLOCK_S", "_fm.EDGE_BLOCK_S")
    fsm_header = (
        '"""全图巡路 · 八阶段平台巡逻状态机（从 fullmap_motion.py 拆分）。"""\n'
        "from __future__ import annotations\n\n"
        "import math\n"
        "import random\n"
        "import threading\n"
        "import time\n"
        "from enum import Enum\n"
        "from typing import Optional\n\n"
        "import fullmap_motion as _fm\n"
        "from fullmap_motion import (\n"
        "    ALIGN_TOL,\n"
        "    DWELL_BIAS_FORWARD_PX,\n"
        "    DWELL_DANGER_RADIUS_PX,\n"
        "    DWELL_LOOKAHEAD_GAP_PX,\n"
        "    DWELL_MIN_SPAN_PX,\n"
        "    DWELL_NEAR_MAX_FRAC,\n"
        "    DWELL_NEAR_MAX_PX,\n"
        "    DWELL_POINT_MODE_ARRIVAL_BIAS,\n"
        "    DWELL_POINT_MODE_CENTER,\n"
        "    DWELL_POINT_TRIES,\n"
        "    DWELL_REPEAT_SHIFT_PX,\n"
        "    DWELL_STAY_PROB,\n"
        "    INTERRUPT_COOLDOWN_S,\n"
        "    INTERRUPT_OBSERVE_S,\n"
        "    INTERRUPT_WAIT_MAX_S,\n"
        "    KEY_LEFT,\n"
        "    KEY_RIGHT,\n"
        "    NO_REACHABLE_BACKOFF_S,\n"
        "    PID_UNKNOWN_RECOVER_S,\n"
        "    PID_UNKNOWN_WAIT_S,\n"
        "    ROPE_SNAP_X_TOL,\n"
        "    ROPE_STUCK_S,\n"
        "    V5_FIT_Y_TOL,\n"
        "    VERIFY_LANDING_EXTEND_S,\n"
        "    WALK_TIMEOUT,\n"
        "    WALK_TOL,\n"
        "    _dwell_range_pair,\n"
        "    effective_safe_margin,\n"
        ")\n\n"
    )
    Path("examples/fullmap_patrol_fsm.py").write_text(
        fsm_header + part_fsm_fixed, encoding="utf-8"
    )

    # 2. examples/fullmap_motion_selftest.py
    part_test_fixed = (
        part_test
        .replace("    global EDGE_BLOCK_S\n", "")
        .replace("EDGE_BLOCK_S", "_fm.EDGE_BLOCK_S")
    )
    test_header = (
        '"""全图巡路 · 动作执行器与巡逻状态机离线自测（从 fullmap_motion.py 拆分）。"""\n'
        "from __future__ import annotations\n\n"
        "import fullmap_motion as _fm\n"
        "from fullmap_motion import *  # noqa: F401,F403\n\n"
    )
    Path("examples/fullmap_motion_selftest.py").write_text(
        test_header + part_test_fixed, encoding="utf-8"
    )

    # 3. 更新 examples/fullmap_motion.py（保留原入口與對外 re-export）
    motion_footer = (
        "\n\n# ---------------- 兼容导出（保持外部 import 路径不变）----------------\n"
        'if __name__ == "__main__":\n'
        "    import sys\n"
        '    sys.modules.setdefault("fullmap_motion", sys.modules[__name__])\n\n'
        "from fullmap_patrol_fsm import (  # noqa: E402,F401\n"
        "    AsyncMotionRunner,\n"
        "    PatrolPhase,\n"
        "    PlatformPatrolFSM,\n"
        ")\n\n"
        'if __name__ == "__main__":\n'
        "    from fullmap_motion_selftest import _patrol_selftest, _selftest\n\n"
        "    _selftest()\n"
        "    _patrol_selftest()\n"
    )
    src.write_text(part_motion + motion_footer, encoding="utf-8")

    for p in [
        Path("examples/fullmap_motion.py"),
        Path("examples/fullmap_patrol_fsm.py"),
        Path("examples/fullmap_motion_selftest.py"),
    ]:
        print(f"{p}: {p.stat().st_size / 1024:.1f} KB")


if __name__ == "__main__":
    main()
