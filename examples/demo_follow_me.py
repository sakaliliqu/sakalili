# -*- coding: utf-8 -*-
"""Entry point for demo_follow_me (losslessly split into <200 KB parts)."""

from pathlib import Path as _Path

_BASE_DIR = _Path(__file__).resolve().parent
_PARTS = ['demo_follow_me_part1.py', 'demo_follow_me_part2.py', 'demo_follow_me_part3.py', 'demo_follow_me_part4.py', 'demo_follow_me_part5.py', 'demo_follow_me_part6.py']

for _part_name in _PARTS:
    _part_path = _BASE_DIR / _part_name
    exec(compile(_part_path.read_text(encoding="utf-8"), str(_part_path), "exec"), globals())
