"""Patch examples/fullmap_motion.py for two rope-climbing bug fixes:

1. Stop holding KEY_UP/KEY_DOWN in _climb_until_top() as soon as
   _reached_rope_target() confirms arrival on the target platform, preventing
   overshooting onto stacked upper ladders (e.g. map 103000101 P19->P10->P1).
2. Treat self._cancel_requested the same as last_walk_priority_interrupted in
   static_rope_grab(), so async combat takeover cancellations do not log false
   alignment failures with stale pre-walk coordinates.
"""
from __future__ import annotations

import argparse
import py_compile
import sys
from pathlib import Path

TARGET = Path("examples/fullmap_motion.py")

REPLACEMENTS = [
    (
        "    def _climb_until_top(self, vert: str, max_sec: float = CLIMB_CLIMB_MAX_S) -> bool:",
        "    def _climb_until_top(self, vert: str, max_sec: float = CLIMB_CLIMB_MAX_S,\n"
        "                         target_bounds=None) -> bool:",
    ),
    (
        "            pos = self._pos()\n"
        "            if pos is not None:\n"
        "                y = float(pos[1])\n"
        "                progress = (((last_y - y) if vert == KEY_UP else (y - last_y))\n"
        "                            if last_y is not None else 0.0)\n"
        "                if last_y is not None and progress >= 2.0:\n"
        "                    moved = True\n"
        "                    still_since = None\n"
        "                elif last_y is not None and moved:",
        "            if self._reached_rope_target(target_bounds, up=(vert == KEY_UP)):\n"
        "                moved = True\n"
        "                break\n"
        "            pos = self._pos()\n"
        "            if pos is not None:\n"
        "                y = float(pos[1])\n"
        "                progress = (((last_y - y) if vert == KEY_UP else (y - last_y))\n"
        "                            if last_y is not None else 0.0)\n"
        "                if last_y is not None and progress >= 2.0:\n"
        "                    moved = True\n"
        "                    still_since = None\n"
        "                elif last_y is not None and moved:",
    ),
    (
        "                    climbed = self._climb_until_top(vert, timeout_sec)",
        "                    climbed = self._climb_until_top(\n"
        "                        vert, timeout_sec, target_bounds=target_bounds)",
    ),
    (
        "            climbed = (self._climb_until_top(vert, timeout_sec)\n"
        "                       if timeout_sec is not None else self._climb_until_top(vert))",
        "            climbed = (self._climb_until_top(vert, timeout_sec, target_bounds=target_bounds)\n"
        "                       if timeout_sec is not None\n"
        "                       else self._climb_until_top(vert, target_bounds=target_bounds))",
    ),
    (
        "                if self.last_walk_priority_interrupted:\n"
        "                    return False\n"
        "                self.log(\"⚠️ [跳抓] 绳下对齐失败：x=%.1f 绳轴 %.1f（偏差 %.1fpx）\"\n"
        "                         % (cur_x, rope_x, cur_x - rope_x))",
        "                if self._cancel_requested or self.last_walk_priority_interrupted:\n"
        "                    return False\n"
        "                _fail_x = _best_x(self._pos())\n"
        "                _log_x = _fail_x if _fail_x is not None else cur_x\n"
        "                self.log(\"⚠️ [跳抓] 绳下对齐失败：x=%.1f 绳轴 %.1f（偏差 %.1fpx）\"\n"
        "                         % (_log_x, rope_x, _log_x - rope_x))",
    ),
]


def apply_patch() -> bool:
    text = TARGET.read_text(encoding="utf-8")
    changed = False
    for old, new in REPLACEMENTS:
        if new in text:
            continue
        if old not in text:
            raise RuntimeError(f"Anchor not found in {TARGET}: {old!r}")
        text = text.replace(old, new, 1)
        changed = True
    if changed:
        TARGET.write_text(text, encoding="utf-8")
    return changed


def verify() -> None:
    text = TARGET.read_text(encoding="utf-8")
    for _, new in REPLACEMENTS:
        if new not in text:
            raise AssertionError(f"Expected patched snippet missing: {new!r}")
    py_compile.compile(str(TARGET), doraise=True)
    print("[OK] fullmap_motion.py patched and compiled")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    changed = apply_patch()
    print(f"Patch applied (changed={changed})")
    if args.verify:
        verify()


if __name__ == "__main__":
    main()
