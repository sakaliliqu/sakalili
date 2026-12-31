"""Patch examples/fullmap_graph.py to use asymmetric ladder bottom binding.

Hanging ladders/ropes with bottom more than 5px above the platform surface
(d_bot < -5) will no longer bind bottom_platform_id for direct CLIMB_UP;
instead they fall through to _jump_grab_edge() for parabolic JUMP_GRAB.
"""
from __future__ import annotations

import argparse
import py_compile
import subprocess
import sys
from pathlib import Path

TARGET = Path("examples/fullmap_graph.py")

REPLACEMENTS = [
    (
        "LADDER_BOTTOM_DY = 35      # 底端与平台表面高差必须落在 [-35, +35]",
        "LADDER_BOTTOM_DY_MIN = -5  # 底端允许高于平台表面最多 5px（超过 5px 视为悬空，改走 JUMP_GRAB）\n"
        "LADDER_BOTTOM_DY_MAX = 35  # 底端允许低于/插入平台表面最多 35px\n"
        "LADDER_BOTTOM_DY = 35      # 兼容保留：旧对称常量别名",
    ),
    (
        "if abs(d_bot) <= LADDER_BOTTOM_DY:",
        "if LADDER_BOTTOM_DY_MIN <= d_bot <= LADDER_BOTTOM_DY_MAX:",
    ),
    (
        "TOPOLOGY_RULES_VERSION = 7",
        "# 8（2026-12-31）：梯绳底端绑定改非对称阈值 [-5, +35]，悬空超过 5px 不再直连 CLIMB_UP，改由 JUMP_GRAB 建边\n"
        "TOPOLOGY_RULES_VERSION = 8",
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
    subprocess.run([sys.executable, str(TARGET), "--self-test"], check=True)
    print("[OK] fullmap_graph.py patched, compiled, and passed --self-test")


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
