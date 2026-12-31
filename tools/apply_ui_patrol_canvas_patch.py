"""Patch app/main_window_patrol.py and app/fullmap_canvas_panel.py:

1. Patrol & blacklist dropdowns: highlight platforms with mobs in green
   ('[有怪×N]') and empty platforms in muted gray ('[无怪]'), and show
   '[未知]' when life data is absent.
2. FullmapCanvasPanel: dynamically render to view_label's actual size with
   proportional aspect-fit scaling and redraw on resizeEvent.
"""
from __future__ import annotations

import argparse
import py_compile
from pathlib import Path

PATROL_TARGET = Path("app/main_window_patrol.py")
CANVAS_TARGET = Path("app/fullmap_canvas_panel.py")

PATROL_REPLACEMENTS = [
    (
        "from PySide6.QtGui import QStandardItem",
        "from PySide6.QtGui import QBrush, QColor, QStandardItem",
    ),
    (
        "            if has_life:\n"
        "                sc = int(getattr(node, \"spawn_count\", 0) or 0)\n"
        "                sp_tag = (\" [怪×%d]\" % sc) if sc > 0 else \" [无怪]\"\n"
        "            else:\n"
        "                sp_tag = \"\"\n"
        "            item = QStandardItem(\"P%d%s   x%d~%d   y%d\" % (\n"
        "                pid, sp_tag, int(node.x_min), int(node.x_max), int(node.y)))\n"
        "            item.setData(\"platform:%d\" % pid, Qt.UserRole)",
        "            if has_life:\n"
        "                sc = int(getattr(node, \"spawn_count\", 0) or 0)\n"
        "                sp_tag = (\" [有怪×%d]\" % sc) if sc > 0 else \" [无怪]\"\n"
        "            else:\n"
        "                sc = -1\n"
        "                sp_tag = \" [未知]\"\n"
        "            item = QStandardItem(\"P%d%s   x%d~%d   y%d\" % (\n"
        "                pid, sp_tag, int(node.x_min), int(node.x_max), int(node.y)))\n"
        "            if sc > 0:\n"
        "                item.setForeground(QBrush(QColor(\"#3fb950\")))\n"
        "            elif sc == 0:\n"
        "                item.setForeground(QBrush(QColor(\"#8b949e\")))\n"
        "            item.setData(\"platform:%d\" % pid, Qt.UserRole)",
    ),
]

CANVAS_REPLACEMENTS = [
    (
        "from PySide6.QtWidgets import QCheckBox, QLabel, QVBoxLayout, QWidget",
        "from PySide6.QtWidgets import QCheckBox, QLabel, QSizePolicy, QVBoxLayout, QWidget",
    ),
    (
        "        self.view_label.setMinimumSize(_VIEW_W + 12, _VIEW_H + 12)",
        "        self.view_label.setMinimumSize(320, 220)\n"
        "        self.view_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)",
    ),
    (
        "    # ------------------------------------------------------------------ #\n"
        "    def reset(self) -> None:",
        "    def resizeEvent(self, event) -> None:\n"
        "        super().resizeEvent(event)\n"
        "        self._redraw()\n\n"
        "    # ------------------------------------------------------------------ #\n"
        "    def reset(self) -> None:",
    ),
    (
        "        scale = min(_VIEW_W / float(max(1, bw)), _VIEW_H / float(max(1, bh)))\n"
        "        dw = max(1, int(round(bw * scale)))\n"
        "        dh = max(1, int(round(bh * scale)))\n"
        "        off_x = (_VIEW_W - dw) // 2\n"
        "        off_y = (_VIEW_H - dh) // 2\n"
        "        view = QImage(_VIEW_W, _VIEW_H, QImage.Format_RGB888)",
        "        vw = max(64, int(self.view_label.width()))\n"
        "        vh = max(64, int(self.view_label.height()))\n"
        "        scale = min(vw / float(max(1, bw)), vh / float(max(1, bh)))\n"
        "        dw = max(1, int(round(bw * scale)))\n"
        "        dh = max(1, int(round(bh * scale)))\n"
        "        off_x = (vw - dw) // 2\n"
        "        off_y = (vh - dh) // 2\n"
        "        view = QImage(vw, vh, QImage.Format_RGB888)",
    ),
]


def _patch_file(path: Path, replacements: list[tuple[str, str]], replace_all: bool = False) -> bool:
    text = path.read_text(encoding="utf-8")
    changed = False
    for old, new in replacements:
        if old not in text:
            if new in text:
                continue
            raise RuntimeError(f"Anchor not found in {path}: {old!r}")
        text = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        changed = True
    if changed:
        path.write_text(text, encoding="utf-8")
    return changed


def apply_patch() -> bool:
    c1 = _patch_file(PATROL_TARGET, PATROL_REPLACEMENTS, replace_all=True)
    c2 = _patch_file(CANVAS_TARGET, CANVAS_REPLACEMENTS, replace_all=False)
    return c1 or c2


def verify() -> None:
    for path, reps in ((PATROL_TARGET, PATROL_REPLACEMENTS), (CANVAS_TARGET, CANVAS_REPLACEMENTS)):
        text = path.read_text(encoding="utf-8")
        for _, new in reps:
            if new not in text:
                raise AssertionError(f"Expected snippet missing in {path}: {new!r}")
        py_compile.compile(str(path), doraise=True)
    print("[OK] main_window_patrol.py and fullmap_canvas_panel.py patched and compiled")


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
