"""Phase 2 semantic refactoring for examples/demo_follow_me.py.

Re-classifies all top-level definitions from demo_follow_me_part*.py into
cohesive, semantically named modules (<200 KB each) loaded in safe order:
  1. demo_follow_me_core.py     (imports, constants, globals)
  2. demo_follow_me_config.py   (config, args, state, logging)
  3. demo_follow_me_vision.py   (YOLO, character/realme, vitals, OCR)
  4. demo_follow_me_minimap.py  (minimap, coords, fullmap locator/topology)
  5. demo_follow_me_patrol.py   (movement, jump, rope/ladder, patrol, unstuck)
  6. demo_follow_me_combat.py   (combat, attack, skills, buffs, target)
  7. demo_follow_me_loot.py     (loot, drops, pickup, P9)
  8. demo_follow_me_guard.py    (lie/captcha, safety, reconnect, notify)
  9. demo_follow_me_main.py     (main loop & __main__ entrypoint)
"""
from __future__ import annotations

import ast
import py_compile
from pathlib import Path

TARGET_MAX_BYTES = 185 * 1024

CATEGORIES = [
    ("config", "設定載入、參數解析、狀態管理與日誌輔助。"),
    ("vision", "畫面擷取、YOLO 偵測、主角色（realme）識別與血藍/OCR。"),
    ("minimap", "小地圖座標、參考圖對齊與全圖拓撲定位。"),
    ("patrol", "角色移動、跳躍、爬繩梯、全圖巡路與卡點脫困。"),
    ("combat", "鎖敵、攻擊判定、技能施放與 Buff 管理。"),
    ("loot", "掉落物偵測、拾取走位與 P9 仲裁。"),
    ("guard", "測謊小遊戲、異常守護、斷線重連與企業微信通知。"),
]


def _classify_def(name: str, chunk: str) -> str:
    low = name.lower()
    if low in ("main", "run", "_main", "run_loop"):
        return "main"
    if any(k in low for k in (
        "lie", "captcha", "verify", "reconnect", "disconnect", "guard",
        "safety", "alert", "notify", "wechat", "webhook", "alarm",
        "other_player", "stranger", "gm", "channel", "cc_", "freeze",
    )):
        return "guard"
    if any(k in low for k in (
        "loot", "drop", "pickup", "pick_up", "meso", "item", "p9",
    )):
        return "loot"
    if any(k in low for k in (
        "combat", "attack", "atk", "skill", "buff", "mob", "monster",
        "target", "hit", "face", "facing", "combo", "cast", "potion",
        "heal", "mp_", "hp_", "vital",
    )):
        return "combat"
    if any(k in low for k in (
        "minimap", "world_pos", "canvas", "scroll", "locator", "graph",
        "topo", "map_id", "map_meta", "anchor", "platform_id",
    )):
        return "minimap"
    if any(k in low for k in (
        "patrol", "move", "walk", "jump", "climb", "rope", "ladder",
        "unstuck", "stuck", "nav", "path", "route", "platform", "edge",
        "follow", "turn", "step", "motion", "dir",
    )):
        return "patrol"
    if any(k in low for k in (
        "yolo", "detect", "frame", "screen", "crop", "ocr", "realme",
        "player", "bbox", "box", "iou", "overlap", "shm", "vision",
        "template", "match", "color",
    )):
        return "vision"
    if any(k in low for k in (
        "config", "cfg", "setting", "arg", "load", "save", "json",
        "log", "debug", "stat", "state", "key", "input", "serial",
        "sleep", "wait", "rand", "jitter", "human",
    )):
        return "config"

    snippet = chunk[:300].lower()
    if any(k in snippet for k in ("测谎", "重连", "微信", "通知", "安全")):
        return "guard"
    if any(k in snippet for k in ("拾取", "掉落", "loot")):
        return "loot"
    if any(k in snippet for k in ("攻击", "打怪", "技能", "buff", "怪")):
        return "combat"
    if any(k in snippet for k in ("小地图", "全图", "拓扑", "minimap")):
        return "minimap"
    if any(k in snippet for k in ("巡路", "爬绳", "跳", "平台", "走位")):
        return "patrol"
    if any(k in snippet for k in ("yolo", "realme", "ocr", "识别", "检测")):
        return "vision"
    return "config"


def _is_main_guard(node: ast.AST) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if isinstance(test, ast.Compare) and isinstance(test.left, ast.Name) and test.left.id == "__name__":
        return True
    return False


def main() -> None:
    ex_dir = Path("examples")
    part_paths = sorted(ex_dir.glob("demo_follow_me_part*.py"))
    if not part_paths:
        raise RuntimeError("No demo_follow_me_part*.py files found")

    future_seen: set[str] = set()
    future_lines: list[str] = []
    core_chunks: list[str] = []
    main_chunks: list[str] = []
    main_guards: list[str] = []
    buckets: dict[str, list[tuple[str, str]]] = {cat: [] for cat, _ in CATEGORIES}
    orig_defs: list[str] = []

    for pp in part_paths:
        text = pp.read_text(encoding="utf-8")
        lines = text.splitlines(keepends=True)
        tree = ast.parse(text)
        cursor = 0
        for node in tree.body:
            end_idx = node.end_lineno
            chunk = "".join(lines[cursor:end_idx])
            cursor = end_idx
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                s = chunk.strip()
                if s not in future_seen:
                    future_seen.add(s)
                    future_lines.append(s + "\n")
                continue
            if _is_main_guard(node):
                main_guards.append(chunk)
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                orig_defs.append(node.name)
                cat = _classify_def(node.name, chunk)
                if cat == "main":
                    main_chunks.append(chunk)
                else:
                    buckets[cat].append((node.name, chunk))
            else:
                core_chunks.append(chunk)
        if cursor < len(lines):
            tail = "".join(lines[cursor:])
            if tail.strip():
                core_chunks.append(tail)

    future_header = "".join(future_lines)
    generated: list[Path] = []
    load_order: list[str] = []
    new_defs: list[str] = []

    def _write_buckets(base_name: str, doc: str, chunks: list[str]) -> None:
        if not chunks:
            return
        sub_list: list[list[str]] = []
        cur: list[str] = []
        cur_b = 0
        for ch in chunks:
            b = len(ch.encode("utf-8"))
            if cur and cur_b + b > TARGET_MAX_BYTES:
                sub_list.append(cur)
                cur = []
                cur_b = 0
            cur.append(ch)
            cur_b += b
        if cur:
            sub_list.append(cur)
        for idx, sub in enumerate(sub_list, start=1):
            suffix = "" if idx == 1 else f"_ext{idx - 1}"
            fname = f"demo_follow_me_{base_name}{suffix}.py"
            p = ex_dir / fname
            content = (
                "# -*- coding: utf-8 -*-\n"
                f'"""{doc}"""\n\n'
                + future_header
                + "".join(sub)
            )
            p.write_text(content, encoding="utf-8")
            generated.append(p)
            load_order.append(fname)

    # 1. Core (imports, constants, globals)
    _write_buckets("core", "demo_follow_me 共用匯入、常數與全域狀態初始化。", core_chunks)

    # 2. Semantic feature modules
    for cat, doc in CATEGORIES:
        entries = buckets[cat]
        new_defs.extend(name for name, _ in entries)
        _write_buckets(cat, f"demo_follow_me 語意模組：{doc}", [ch for _, ch in entries])

    # 3. Main loop & __main__ guard
    for ch in main_chunks:
        t = ast.parse(ch)
        for n in t.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                new_defs.append(n.name)
    _write_buckets("main", "demo_follow_me 主迴圈與啟動入口。", main_chunks + main_guards)

    # 4. Rewrite entrypoint examples/demo_follow_me.py
    entry_path = ex_dir / "demo_follow_me.py"
    loader_lines = [
        "# -*- coding: utf-8 -*-\n",
        '"""demo_follow_me 主入口（依功能語意模組順序載入）。"""\n\n',
        future_header,
        "from pathlib import Path as _Path\n\n",
        "_BASE_DIR = _Path(__file__).resolve().parent\n",
        f"_MODULES = {load_order!r}\n\n",
        "for _mod_name in _MODULES:\n",
        "    _mod_path = _BASE_DIR / _mod_name\n",
        '    exec(compile(_mod_path.read_text(encoding="utf-8"), str(_mod_path), "exec"), globals())\n',
    ]
    entry_path.write_text("".join(loader_lines), encoding="utf-8")
    generated.append(entry_path)

    # 5. Assert 100% definition preservation & syntax check
    assert sorted(new_defs) == sorted(orig_defs), (
        f"Definition mismatch! orig={len(orig_defs)} new={len(new_defs)}"
    )
    for p in generated:
        py_compile.compile(str(p), doraise=True)
        print(f"{p}: {p.stat().st_size / 1024:.1f} KB [syntax OK]")
    print(f"Verified {len(orig_defs)} top-level defs/classes preserved 100%.")


if __name__ == "__main__":
    main()
