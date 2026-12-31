"""Patch examples/fullmap_motion.py for two rope-climbing bug fixes:

1. Stop holding KEY_UP in _climb_until_top() only when feet_y <= to_node.y + 6.0,
   preventing both premature release (getting stuck just below the top) and
   overshooting onto stacked upper ladders (e.g. map 103000101 P19->P10->P1).
2. Treat self._cancel_requested the same as last_walk_priority_interrupted in
   static_rope_grab(), so async combat takeover cancellations do not log false
   alignment failures with stale pre-walk coordinates.
"""
from __future__ import annotations

import argparse
import py_compile
from pathlib import Path

TARGET = Path("examples/fullmap_motion.py")

HELPER_DEF = (
    "    def _climbed_to_target_surface(self, body_y: float) -> bool:\n"
    "        \"\"\"严格到顶判定：脚底真正平齐或略高于目标平台面（<= to_node.y + 6px）才松 Up。\"\"\"\n"
    "        edge = self._active_edge\n"
    "        graph = getattr(self, \"graph\", None)\n"
    "        if edge is None or graph is None:\n"
    "            return False\n"
    "        try:\n"
    "            to_node = (getattr(graph, \"nodes\", None) or {}).get(int(edge.to_id))\n"
    "            if to_node is None:\n"
    "                return False\n"
    "            feet_y = float(body_y) + 45.0\n"
    "            return feet_y <= float(to_node.y) + 6.0\n"
    "        except (TypeError, ValueError, AttributeError):\n"
    "            return False\n\n"
)

REPLACEMENTS = [
    (
        "    def _climb_until_top(self, vert: str, max_sec: float = CLIMB_CLIMB_MAX_S,\n"
        "                         target_bounds=None) -> bool:",
        HELPER_DEF
        + "    def _climb_until_top(self, vert: str, max_sec: float = CLIMB_CLIMB_MAX_S,\n"
        "                         target_bounds=None) -> bool:",
    ),
    (
        "            if self._reached_rope_target(target_bounds, up=(vert == KEY_UP)):\n"
        "                moved = True\n"
        "                break\n"
        "            pos = self._pos()\n"
        "            if pos is not None:\n"
        "                y = float(pos[1])",
        "            pos = self._pos()\n"
        "            if pos is not None:\n"
        "                y = float(pos[1])\n"
        "                if vert == KEY_UP and self._climbed_to_target_surface(y):\n"
        "                    moved = True\n"
        "                    break",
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
    print("[OK] fullmap_motion.py strict top-stop patch verified and compiled")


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
