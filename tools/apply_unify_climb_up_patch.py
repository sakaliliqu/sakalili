#!/usr/bin/env python3
"""Patch examples/fullmap_motion.py to route CLIMB_UP to unified jump-grab logic."""
from __future__ import annotations

import argparse
import pathlib
import py_compile
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
TARGET = ROOT / "examples" / "fullmap_motion.py"

OLD_BLOCK = '''        if act in ("CLIMB_UP", "CLIMB_DOWN"):
            return self.climb_ladder(edge.trigger_x, up=(act == "CLIMB_UP"),
                                     bounds=from_bounds,
                                     target_bounds=to_bounds)'''

NEW_BLOCK = '''        if act == "CLIMB_UP":
            if edge.trigger_x is None:
                return False
            rope_x = float(edge.trigger_x)
            if from_bounds and not (float(from_bounds[0]) <= rope_x <= float(from_bounds[1])):
                return self.jump_grab(edge, from_bounds, to_bounds)
            return self.static_rope_grab(edge, from_bounds, to_bounds,
                                         walk_to_rope=True)
        if act == "CLIMB_DOWN":
            return self.climb_ladder(edge.trigger_x, up=False,
                                     bounds=from_bounds,
                                     target_bounds=to_bounds)'''


def apply_patch() -> bool:
    text = TARGET.read_text(encoding="utf-8")
    if NEW_BLOCK in text:
        print("[ok] examples/fullmap_motion.py already patched.")
        return False
    if OLD_BLOCK not in text:
        raise RuntimeError("Anchor block not found in examples/fullmap_motion.py")
    updated = text.replace(OLD_BLOCK, NEW_BLOCK, 1)
    TARGET.write_text(updated, encoding="utf-8")
    print("[patched] examples/fullmap_motion.py: CLIMB_UP routed to unified jump-grab logic.")
    return True


def verify() -> None:
    py_compile.compile(str(TARGET), doraise=True)
    text = TARGET.read_text(encoding="utf-8")
    assert NEW_BLOCK in text, "Patched block missing"
    assert OLD_BLOCK not in text, "Old block still present"
    print("[verify] py_compile and anchor checks passed.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    apply_patch()
    if args.verify:
        verify()
    return 0


if __name__ == "__main__":
    sys.exit(main())
