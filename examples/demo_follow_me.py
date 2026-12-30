# -*- coding: utf-8 -*-
"""demo_follow_me 主入口（依功能語意模組順序載入）。"""

from pathlib import Path as _Path

_BASE_DIR = _Path(__file__).resolve().parent
_MODULES = [
    'demo_follow_me_config.py',
    'demo_follow_me_core.py',
    'demo_follow_me_vision.py',
    'demo_follow_me_minimap.py',
    'demo_follow_me_patrol.py',
    'demo_follow_me_combat.py',
    'demo_follow_me_combat_ext1.py',
    'demo_follow_me_loot.py',
    'demo_follow_me_guard.py',
    'demo_follow_me_main.py',
]

for _mod_name in _MODULES:
    _mod_path = _BASE_DIR / _mod_name
    exec(compile(_mod_path.read_text(encoding="utf-8"), str(_mod_path), "exec"), globals())
