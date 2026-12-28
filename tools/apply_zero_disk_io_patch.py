#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""將高頻寫盤與高頻磁碟 stat 徹底降到接近零：
1. _publish_realme_final ↔ _final_realme_display_det：改走 shm_ipc（SHM 正常時 0 寫盤）。
2. _publish_minimap_demand ↔ minimap_state._read_demand_raw：改走 shm_ipc（SHM 正常時 0 寫盤）。
3. Ugp1Bridge._write_um_state ↔ _um_state / _um_shapes_active：改走 shm_ipc，平時心跳/動作幀 0 寫盤，僅連線與小遊戲邊沿落盤。
4. _ptr_trail_flush ↔ _refresh_pointer_trail：改走 shm_ipc；_ptr_save 與 manual_forward 游標交接去重降頻。
5. patrol_path / minimap_state / vitals / live_results：SHM 正常時關閉 1s 週期性 JSON 冷備寫盤（可設 YSD_JSON_BACKUP=1 開啟）。
6. main_window_io._append_log：改為 2s/64 行批次寫盤 + 運行期 2MB 輪替，未開詳細日誌時刷屏行不寫盤。
7. attack_mouse.csv 預設停寫（attack_mouse_csv_enabled=False）；minimap_reference.get_reference 加 2s stat 節流。
"""

from __future__ import annotations

import os
import py_compile
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path


def _detect_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here, here.parent, Path.cwd()):
        if ((cand / "app" / "shm_ipc.py").is_file()
                and (cand / "examples" / "fullmap_p9.py").is_file()):
            return cand
    return here.parent


ROOT = _detect_root()


def patch_file(rel: str, replacements: list[tuple[str, str]]) -> bool:
    path = ROOT / rel
    orig = path.read_text(encoding="utf-8")
    text = orig
    for idx, (old, new) in enumerate(replacements, 1):
        if new in text and old not in text:
            continue
        cnt = text.count(old)
        if cnt != 1:
            raise RuntimeError(f"{rel} patch #{idx} expected count=1, got {cnt}")
        text = text.replace(old, new, 1)
    changed = (text != orig)
    if changed:
        path.write_text(text, encoding="utf-8", newline="\n")
    py_compile.compile(str(path), doraise=True)
    print(f"[{'UPDATED' if changed else 'ALREADY_OK'}] {rel}")
    return changed


def apply_all() -> int:
    changed = 0

    # 1. app/live_results.py: SHM 正常時跳過 1s JSON 冷備寫盤
    changed += int(patch_file("app/live_results.py", [
        (
            "_DIRTY_INTERVAL_S = 0.20\n"
            "_JSON_BACKUP_INTERVAL_S = 1.0",
            "_DIRTY_INTERVAL_S = 0.20\n"
            "_JSON_BACKUP_INTERVAL_S = 1.0\n"
            "_JSON_BACKUP_ENABLED = os.environ.get(\"YSD_JSON_BACKUP\", \"\").strip().lower() in (\"1\", \"true\", \"yes\", \"on\")",
        ),
        (
            "def publish(payload: dict, path: str | None = None) -> None:\n"
            "    \"\"\"优先零延迟写入共享内存；JSON 文件按 1s 冷备（SHM 不可用时回退 200ms 原子写盘）。\"\"\"\n"
            "    target = path or result_path()\n"
            "    shm_ok = _shm_ipc.write_channel(target, payload)\n"
            "    _pending[target] = payload\n"
            "    now = time.monotonic()\n"
            "    last = _last_flush_at.get(target, 0.0)\n"
            "    interval = _JSON_BACKUP_INTERVAL_S if shm_ok else _DIRTY_INTERVAL_S\n"
            "    if now - last >= interval:\n"
            "        _flush_path(target)",
            "def publish(payload: dict, path: str | None = None) -> None:\n"
            "    \"\"\"优先零延迟写入共享内存（SHM 正常时零写盘，避免高频 .tmp 触发资源管理器刷新）；\n"
            "    仅 SHM 不可用或显式开启 YSD_JSON_BACKUP=1 时回退原子写盘。\"\"\"\n"
            "    target = path or result_path()\n"
            "    shm_ok = _shm_ipc.write_channel(target, payload)\n"
            "    _pending[target] = payload\n"
            "    if shm_ok and not _JSON_BACKUP_ENABLED:\n"
            "        return\n"
            "    now = time.monotonic()\n"
            "    last = _last_flush_at.get(target, 0.0)\n"
            "    interval = _JSON_BACKUP_INTERVAL_S if shm_ok else _DIRTY_INTERVAL_S\n"
            "    if now - last >= interval:\n"
            "        _flush_path(target)",
        ),
    ]))

    # 2. app/minimap_state.py: SHM 正常時跳過 1s 冷備 + _read_demand_raw 優先讀 SHM
    changed += int(patch_file("app/minimap_state.py", [
        (
            "_DIRTY_INTERVAL_S = 0.015       # SHM 不可用时的纯文件写盘最小间隔（秒）\n"
            "_JSON_BACKUP_INTERVAL_S = 1.0   # SHM 正常时的 JSON 冷备落盘间隔（供外部调试工具读）",
            "_DIRTY_INTERVAL_S = 0.015       # SHM 不可用时的纯文件写盘最小间隔（秒）\n"
            "_JSON_BACKUP_INTERVAL_S = 1.0   # 显式开启 YSD_JSON_BACKUP=1 时的 JSON 冷备间隔（秒）\n"
            "_JSON_BACKUP_ENABLED = os.environ.get(\"YSD_JSON_BACKUP\", \"\").strip().lower() in (\"1\", \"true\", \"yes\", \"on\")",
        ),
        (
            "DEMAND_NAME = \"runtime_demand.json\"\n"
            "_DEMAND_CACHE: dict = {\"at\": 0.0, \"hz\": 25.0, \"raw\": None}",
            "DEMAND_NAME = \"runtime_demand.json\"\n"
            "_DEMAND_CACHE: dict = {\"at\": 0.0, \"hz\": 25.0, \"raw\": None, \"shm_seq\": None}",
        ),
        (
            "def _read_demand_raw(default_hz: float = 25.0) -> dict:\n"
            "    \"\"\"读需求文件原始 dict（0.2s 缓存）；缺失/损坏返回空 dict。\"\"\"\n"
            "    now = time.monotonic()\n"
            "    cached = _DEMAND_CACHE.get(\"raw\")\n"
            "    if cached is not None and now - float(_DEMAND_CACHE.get(\"at\") or 0.0) < 0.2:\n"
            "        return cached\n"
            "    raw: dict = {}\n"
            "    try:\n"
            "        with open(demand_path(), \"r\", encoding=\"utf-8\") as fh:\n"
            "            got = json.load(fh, parse_constant=_reject_json_constant)\n"
            "        if isinstance(got, dict):\n"
            "            raw = got\n"
            "    except (OSError, ValueError, TypeError):\n"
            "        raw = {}",
            "def _read_demand_raw(default_hz: float = 25.0) -> dict:\n"
            "    \"\"\"读需求状态原始 dict（优先 SHM，0.2s 缓存，SHM 不可用时回退 JSON）；缺失/损坏返回空 dict。\"\"\"\n"
            "    now = time.monotonic()\n"
            "    cached = _DEMAND_CACHE.get(\"raw\")\n"
            "    if cached is not None and now - float(_DEMAND_CACHE.get(\"at\") or 0.0) < 0.2:\n"
            "        return cached\n"
            "    raw: dict = {}\n"
            "    dpath = demand_path()\n"
            "    shm_hit = False\n"
            "    try:\n"
            "        got_shm = _shm_ipc.read_channel(dpath, last_seq=_DEMAND_CACHE.get(\"shm_seq\"))\n"
            "        if got_shm is not None:\n"
            "            seq, got_data = got_shm\n"
            "            if got_data is _shm_ipc.UNCHANGED and isinstance(cached, dict):\n"
            "                _DEMAND_CACHE[\"at\"] = now\n"
            "                return cached\n"
            "            if isinstance(got_data, dict):\n"
            "                _DEMAND_CACHE[\"shm_seq\"] = seq\n"
            "                raw = got_data\n"
            "                shm_hit = True\n"
            "    except Exception:\n"
            "        shm_hit = False\n"
            "    if not shm_hit:\n"
            "        try:\n"
            "            with open(dpath, \"r\", encoding=\"utf-8\") as fh:\n"
            "                got = json.load(fh, parse_constant=_reject_json_constant)\n"
            "            if isinstance(got, dict):\n"
            "                raw = got\n"
            "        except (OSError, ValueError, TypeError):\n"
            "            raw = {}",
        ),
        (
            "    target = path or state_path()\n"
            "    shm_ok = _shm_ipc.write_channel(target, payload)\n"
            "    _pending[target] = payload\n"
            "\n"
            "    now = now_mono\n"
            "    last = _last_flush_at.get(target, 0.0)\n"
            "    interval = _JSON_BACKUP_INTERVAL_S if shm_ok else _DIRTY_INTERVAL_S\n"
            "    if now - last >= interval:\n"
            "        _flush_path(target)",
            "    target = path or state_path()\n"
            "    shm_ok = _shm_ipc.write_channel(target, payload)\n"
            "    _pending[target] = payload\n"
            "    if shm_ok and not _JSON_BACKUP_ENABLED:\n"
            "        return payload\n"
            "\n"
            "    now = now_mono\n"
            "    last = _last_flush_at.get(target, 0.0)\n"
            "    interval = _JSON_BACKUP_INTERVAL_S if shm_ok else _DIRTY_INTERVAL_S\n"
            "    if now - last >= interval:\n"
            "        _flush_path(target)",
        ),
    ]))

    # 3. app/vitals.py: SHM 正常時跳過 1s JSON 冷備寫盤
    changed += int(patch_file("app/vitals.py", [
        (
            "_VITAL_JSON_BACKUP_S = 1.0\n"
            "_VITAL_LAST_DISK_AT: dict[str, float] = {}",
            "_VITAL_JSON_BACKUP_S = 1.0\n"
            "_VITAL_JSON_BACKUP_ENABLED = os.environ.get(\"YSD_JSON_BACKUP\", \"\").strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "_VITAL_LAST_DISK_AT: dict[str, float] = {}",
        ),
        (
            "    shm_ok = _shm_ipc.write_channel(target, payload, size=32768)\n"
            "    now = time.monotonic()\n"
            "    if shm_ok and (now - _VITAL_LAST_DISK_AT.get(target, 0.0)) < _VITAL_JSON_BACKUP_S:\n"
            "        return",
            "    shm_ok = _shm_ipc.write_channel(target, payload, size=32768)\n"
            "    if shm_ok and not _VITAL_JSON_BACKUP_ENABLED:\n"
            "        return\n"
            "    now = time.monotonic()\n"
            "    if shm_ok and (now - _VITAL_LAST_DISK_AT.get(target, 0.0)) < _VITAL_JSON_BACKUP_S:\n"
            "        return",
        ),
    ]))

    # 4. examples/fullmap_p9.py: patrol_path 寫進 SHM 成功時不重複寫盤
    changed += int(patch_file("examples/fullmap_p9.py", [
        (
            "    out_path = os.path.join(out_dir, \"patrol_path.json\")\n"
            "    try:\n"
            "        from app import shm_ipc as _shm_ipc\n"
            "        _shm_ipc.write_channel(out_path, payload, size=16384)\n"
            "    except Exception:\n"
            "        pass\n"
            "    try:\n"
            "        tmp = out_path + \".tmp\"\n"
            "        with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "            json.dump(payload, fh)\n"
            "        os.replace(tmp, out_path)\n"
            "    except OSError:\n"
            "        pass",
            "    out_path = os.path.join(out_dir, \"patrol_path.json\")\n"
            "    shm_ok = False\n"
            "    try:\n"
            "        from app import shm_ipc as _shm_ipc\n"
            "        shm_ok = bool(_shm_ipc.write_channel(out_path, payload, size=16384))\n"
            "    except Exception:\n"
            "        shm_ok = False\n"
            "    if shm_ok and os.environ.get(\"YSD_JSON_BACKUP\", \"\").strip().lower() not in (\"1\", \"true\", \"yes\", \"on\"):\n"
            "        return\n"
            "    try:\n"
            "        tmp = out_path + \".tmp\"\n"
            "        with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "            json.dump(payload, fh)\n"
            "        os.replace(tmp, out_path)\n"
            "    except OSError:\n"
            "        pass",
        ),
    ]))

    # 5. examples/demo_follow_me_vision.py: _publish_realme_final 改走 shm_ipc（SHM 正常時 0 寫盤）
    changed += int(patch_file("examples/demo_follow_me_vision.py", [
        (
            "        path = os.path.join(os.path.dirname(_KEY_CONFIG_PATH),\n"
            "                            \"realme_final_selection.json\")\n"
            "        tmp = \"%s.%d.tmp\" % (path, os.getpid())\n"
            "        with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "            json.dump(payload, fh, ensure_ascii=False)\n"
            "        os.replace(tmp, path)",
            "        path = os.path.join(os.path.dirname(_KEY_CONFIG_PATH),\n"
            "                            \"realme_final_selection.json\")\n"
            "        shm_ok = False\n"
            "        try:\n"
            "            from app import shm_ipc as _shm_ipc\n"
            "            shm_ok = bool(_shm_ipc.write_channel(path, payload, size=8192))\n"
            "        except Exception:\n"
            "            shm_ok = False\n"
            "        if shm_ok:\n"
            "            return\n"
            "        now_d = time.monotonic()\n"
            "        if now_d - float(getattr(_publish_realme_final, \"_disk_at\", 0.0)) < 0.25:\n"
            "            return\n"
            "        _publish_realme_final._disk_at = now_d\n"
            "        tmp = \"%s.%d.tmp\" % (path, os.getpid())\n"
            "        with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "            json.dump(payload, fh, ensure_ascii=False)\n"
            "        os.replace(tmp, path)",
        ),
    ]))

    # 6. examples/demo_follow_me_minimap.py: _publish_minimap_demand 改走 shm_ipc + 硬節流
    changed += int(patch_file("examples/demo_follow_me_minimap.py", [
        (
            "def _publish_minimap_demand(state, hz: float) -> None:\n"
            "    \"\"\"把帧率需求 + realme 锚点门控椭圆原子写盘（0.1s 节流）。\"\"\"\n"
            "    now = time.monotonic()\n"
            "    hz = float(hz)\n"
            "    prev = float(state.get(\"mm_demand_hz\") or 0.0)\n"
            "    gate = state.get(\"rp_gate\")\n"
            "    gatev = ([round(float(v), 1) for v in gate]\n"
            "             if gate is not None and len(gate) == 4 else None)\n"
            "    if (abs(prev - hz) < 0.1\n"
            "            and gatev == (state.get(\"mm_demand_gate\") or None)\n"
            "            and now - float(state.get(\"mm_demand_at\") or 0.0) < 0.1):\n"
            "        return\n"
            "    state[\"mm_demand_hz\"] = hz\n"
            "    state[\"mm_demand_gate\"] = gatev\n"
            "    state[\"mm_demand_at\"] = now\n"
            "    try:\n"
            "        tmp = _MINIMAP_DEMAND_PATH + \".tmp\"\n"
            "        with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "            json.dump({\"minimap_hz\": hz, \"realme_gate\": gatev,\n"
            "                       \"updated_at\": time.time()}, fh)\n"
            "        os.replace(tmp, _MINIMAP_DEMAND_PATH)\n"
            "    except OSError:\n"
            "        return",
            "def _publish_minimap_demand(state, hz: float) -> None:\n"
            "    \"\"\"把帧率需求 + realme 锚点门控椭圆优先写入共享内存（SHM 正常时零写盘）。\"\"\"\n"
            "    now = time.monotonic()\n"
            "    hz = float(hz)\n"
            "    prev = float(state.get(\"mm_demand_hz\") or 0.0)\n"
            "    gate = state.get(\"rp_gate\")\n"
            "    gatev = ([round(float(v), 1) for v in gate]\n"
            "             if gate is not None and len(gate) == 4 else None)\n"
            "    same = (abs(prev - hz) < 0.1 and gatev == (state.get(\"mm_demand_gate\") or None))\n"
            "    last_at = float(state.get(\"mm_demand_at\") or 0.0)\n"
            "    if same and (now - last_at) < 1.0:\n"
            "        return\n"
            "    if not same and (now - last_at) < 0.10:\n"
            "        return\n"
            "    state[\"mm_demand_hz\"] = hz\n"
            "    state[\"mm_demand_gate\"] = gatev\n"
            "    state[\"mm_demand_at\"] = now\n"
            "    payload = {\"minimap_hz\": hz, \"realme_gate\": gatev, \"updated_at\": time.time()}\n"
            "    shm_ok = False\n"
            "    try:\n"
            "        from app import shm_ipc as _shm_ipc\n"
            "        shm_ok = bool(_shm_ipc.write_channel(_MINIMAP_DEMAND_PATH, payload, size=8192))\n"
            "    except Exception:\n"
            "        shm_ok = False\n"
            "    if shm_ok:\n"
            "        return\n"
            "    if now - float(state.get(\"mm_demand_disk_at\") or 0.0) < 0.50:\n"
            "        return\n"
            "    state[\"mm_demand_disk_at\"] = now\n"
            "    try:\n"
            "        tmp = _MINIMAP_DEMAND_PATH + \".tmp\"\n"
            "        with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "            json.dump(payload, fh)\n"
            "        os.replace(tmp, _MINIMAP_DEMAND_PATH)\n"
            "    except OSError:\n"
            "        return",
        ),
    ]))

    # 7. app/ugp1_bridge.py: _write_um_state 改走 shm_ipc（平時心跳與動作幀 0 寫盤，僅邊沿變化落盤）
    changed += int(patch_file("app/ugp1_bridge.py", [
        (
            "            tmp = self._um_path + \".tmp\"\n"
            "            try:\n"
            "                with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "                    json.dump(payload, fh, ensure_ascii=False)\n"
            "                os.replace(tmp, self._um_path)\n"
            "            except OSError:\n"
            "                pass",
            "            shm_ok = False\n"
            "            try:\n"
            "                from . import shm_ipc as _shm_ipc\n"
            "                shm_ok = bool(_shm_ipc.write_channel(self._um_path, payload, size=32768))\n"
            "            except Exception:\n"
            "                shm_ok = False\n"
            "            disk_edge = (bool(connected), bool(payload[\"in_minigame\"]),\n"
            "                         bool(payload[\"running\"]), str(payload[\"game_type\"]))\n"
            "            need_disk = (not shm_ok) or (\n"
            "                disk_edge != getattr(self, \"_um_last_disk_edge\", None))\n"
            "            if not need_disk:\n"
            "                return\n"
            "            self._um_last_disk_edge = disk_edge\n"
            "            tmp = self._um_path + \".tmp\"\n"
            "            try:\n"
            "                with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "                    json.dump(payload, fh, ensure_ascii=False)\n"
            "                os.replace(tmp, self._um_path)\n"
            "            except OSError:\n"
            "                pass",
        ),
    ]))

    # 8. examples/demo_follow_me_config.py: _um_state 讀 SHM、_ptr_trail_flush 寫 SHM、_ptr_save 節流去重
    changed += int(patch_file("examples/demo_follow_me_config.py", [
        (
            "    global _UM_LAST_GOOD\n"
            "    data = None\n"
            "    try:\n"
            "        with open(path, \"r\", encoding=\"utf-8\") as fh:\n"
            "            data = json.load(fh)\n"
            "    except Exception:\n"
            "        data = _UM_LAST_GOOD",
            "    global _UM_LAST_GOOD\n"
            "    data = None\n"
            "    shm_hit = False\n"
            "    try:\n"
            "        from app import shm_ipc as _shm_ipc\n"
            "        got = _shm_ipc.read_channel(\n"
            "            path, last_seq=getattr(_um_state, \"_shm_seq\", None))\n"
            "        if got is not None:\n"
            "            seq, got_data = got\n"
            "            shm_hit = True\n"
            "            if got_data is _shm_ipc.UNCHANGED:\n"
            "                data = _UM_LAST_GOOD\n"
            "            elif isinstance(got_data, dict):\n"
            "                _um_state._shm_seq = seq\n"
            "                data = got_data\n"
            "    except Exception:\n"
            "        shm_hit = False\n"
            "    if not shm_hit:\n"
            "        try:\n"
            "            with open(path, \"r\", encoding=\"utf-8\") as fh:\n"
            "                data = json.load(fh)\n"
            "        except Exception:\n"
            "            data = _UM_LAST_GOOD",
        ),
        (
            "    payload = {\"session\": float(state.get(\"ptr_trail_session\") or 0.0),\n"
            "               \"ts\": time.time(), \"points\": trail}\n"
            "    try:\n"
            "        tmp = path + \".tmp\"\n"
            "        with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "            json.dump(payload, fh)\n"
            "        os.replace(tmp, path)\n"
            "    except Exception:\n"
            "        pass",
            "    payload = {\"session\": float(state.get(\"ptr_trail_session\") or 0.0),\n"
            "               \"ts\": time.time(), \"points\": trail}\n"
            "    shm_ok = False\n"
            "    try:\n"
            "        from app import shm_ipc as _shm_ipc\n"
            "        shm_ok = bool(_shm_ipc.write_channel(path, payload, size=65536))\n"
            "    except Exception:\n"
            "        shm_ok = False\n"
            "    if shm_ok:\n"
            "        return\n"
            "    try:\n"
            "        tmp = path + \".tmp\"\n"
            "        with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "            json.dump(payload, fh)\n"
            "        os.replace(tmp, path)\n"
            "    except Exception:\n"
            "        pass",
        ),
        (
            "def _ptr_save(state, info=None) -> None:\n"
            "    \"\"\"记录当前指针模型落点，供下次启动续接（跨进程连续）。\n"
            "\n"
            "    有 client_rect 时同时写归一化 u,v（推荐，跨窗口尺寸可复用）。\n"
            "    \"\"\"\n"
            "    if not CONFIG.get(\"pointer_cursor_state_persist\", True):\n"
            "        return\n"
            "    try:\n"
            "        x = float(state.get(\"ptr_x\"))\n"
            "        y = float(state.get(\"ptr_y\"))\n"
            "    except (TypeError, ValueError):\n"
            "        return\n"
            "    path = _ptr_state_path()\n"
            "    if not path:\n"
            "        return",
            "def _ptr_save(state, info=None, force: bool = False) -> None:\n"
            "    \"\"\"记录当前指针模型落点，供下次启动续接（带 2s + 8px 去重节流，防高频写盘）。\n"
            "\n"
            "    有 client_rect 时同时写归一化 u,v（推荐，跨窗口尺寸可复用）。\n"
            "    \"\"\"\n"
            "    if not CONFIG.get(\"pointer_cursor_state_persist\", True):\n"
            "        return\n"
            "    try:\n"
            "        x = float(state.get(\"ptr_x\"))\n"
            "        y = float(state.get(\"ptr_y\"))\n"
            "    except (TypeError, ValueError):\n"
            "        return\n"
            "    now_s = time.monotonic()\n"
            "    prev_sv = state.get(\"_ptr_save_last\")\n"
            "    if (not force and isinstance(prev_sv, tuple) and len(prev_sv) == 3\n"
            "            and (now_s - prev_sv[0]) < 2.0\n"
            "            and math.hypot(x - prev_sv[1], y - prev_sv[2]) < 8.0):\n"
            "        return\n"
            "    path = _ptr_state_path()\n"
            "    if not path:\n"
            "        return\n"
            "    state[\"_ptr_save_last\"] = (now_s, x, y)",
        ),
    ]))

    # 9. app/main_window_capture.py: 讀端同步優先走 SHM（um_state / realme_final / pointer_trail）
    changed += int(patch_file("app/main_window_capture.py", [
        (
            "        active = False\n"
            "        data = None\n"
            "        try:\n"
            "            with open(os.path.join(app_dir(), \"um_state.json\"),\n"
            "                      encoding=\"utf-8\") as fh:\n"
            "                data = json.load(fh)\n"
            "            self._um_gate_last = data\n"
            "        except (OSError, ValueError, TypeError):\n"
            "            # 宿主原子替换写入时文件可能被瞬时占用：沿用上一次成功读到的状态，\n"
            "            # 由 ts 超时判定是否真的掉线，避免单次读失败造成暂停/恢复抖动。\n"
            "            data = getattr(self, \"_um_gate_last\", None)",
            "        active = False\n"
            "        data = None\n"
            "        um_path = os.path.join(app_dir(), \"um_state.json\")\n"
            "        shm_hit = False\n"
            "        try:\n"
            "            from . import shm_ipc as _shm_ipc\n"
            "            got = _shm_ipc.read_channel(\n"
            "                um_path, last_seq=getattr(self, \"_um_gate_shm_seq\", None))\n"
            "            if got is not None:\n"
            "                seq, got_data = got\n"
            "                shm_hit = True\n"
            "                if got_data is _shm_ipc.UNCHANGED:\n"
            "                    data = getattr(self, \"_um_gate_last\", None)\n"
            "                elif isinstance(got_data, dict):\n"
            "                    self._um_gate_shm_seq = seq\n"
            "                    self._um_gate_last = got_data\n"
            "                    data = got_data\n"
            "        except Exception:\n"
            "            shm_hit = False\n"
            "        if not shm_hit:\n"
            "            try:\n"
            "                with open(um_path, encoding=\"utf-8\") as fh:\n"
            "                    data = json.load(fh)\n"
            "                self._um_gate_last = data\n"
            "            except (OSError, ValueError, TypeError):\n"
            "                # 宿主原子替换写入时文件可能被瞬时占用：沿用上一次成功读到的状态，\n"
            "                # 由 ts 超时判定是否真的掉线，避免单次读失败造成暂停/恢复抖动。\n"
            "                data = getattr(self, \"_um_gate_last\", None)",
        ),
        (
            "    def _final_realme_display_det(self):\n"
            "        \"\"\"读取挂机脚本最终采用的主角色框；过期或无效时不显示。\"\"\"\n"
            "        path = os.path.join(app_dir(), \"realme_final_selection.json\")\n"
            "        try:\n"
            "            age = time.time() - os.path.getmtime(path)\n"
            "            if age > 0.8 or age < -2.0:\n"
            "                return None\n"
            "            with open(path, \"r\", encoding=\"utf-8\") as fh:\n"
            "                data = json.load(fh)",
            "    def _final_realme_display_det(self):\n"
            "        \"\"\"读取挂机脚本最终采用的主角色框（优先 SHM，回退 JSON）；过期或无效时不显示。\"\"\"\n"
            "        path = os.path.join(app_dir(), \"realme_final_selection.json\")\n"
            "        data = None\n"
            "        try:\n"
            "            from . import shm_ipc as _shm_ipc\n"
            "            got = _shm_ipc.read_channel(\n"
            "                path, last_seq=getattr(self, \"_final_realme_shm_seq\", None))\n"
            "            if got is not None:\n"
            "                seq, got_data = got\n"
            "                if got_data is _shm_ipc.UNCHANGED:\n"
            "                    data = getattr(self, \"_final_realme_shm_data\", None)\n"
            "                elif isinstance(got_data, dict):\n"
            "                    self._final_realme_shm_seq = seq\n"
            "                    self._final_realme_shm_data = got_data\n"
            "                    data = got_data\n"
            "                if isinstance(data, dict):\n"
            "                    age = time.time() - float(data.get(\"ts\") or 0.0)\n"
            "                    if age > 0.8 or age < -2.0:\n"
            "                        return None\n"
            "                else:\n"
            "                    return None\n"
            "        except Exception:\n"
            "            data = None\n"
            "        try:\n"
            "            if data is None:\n"
            "                st = os.stat(path)\n"
            "                age = time.time() - st.st_mtime\n"
            "                if age > 0.8 or age < -2.0:\n"
            "                    return None\n"
            "                key = (st.st_mtime_ns, st.st_size)\n"
            "                if key == getattr(self, \"_final_realme_file_key\", None):\n"
            "                    data = getattr(self, \"_final_realme_file_data\", None)\n"
            "                else:\n"
            "                    with open(path, \"r\", encoding=\"utf-8\") as fh:\n"
            "                        data = json.load(fh)\n"
            "                    self._final_realme_file_key = key\n"
            "                    self._final_realme_file_data = data\n"
            "            if not isinstance(data, dict):\n"
            "                return None",
        ),
        (
            "        try:\n"
            "            path = os.path.join(app_dir(), \"pointer_trail.json\")\n"
            "            with open(path, \"r\", encoding=\"utf-8\") as fh:\n"
            "                payload = json.load(fh)\n"
            "            ts = float(payload.get(\"ts\") or 0.0)\n"
            "            raw = payload.get(\"points\") or []\n"
            "        except (OSError, ValueError, TypeError):\n"
            "            return",
            "        path = os.path.join(app_dir(), \"pointer_trail.json\")\n"
            "        payload = None\n"
            "        shm_hit = False\n"
            "        try:\n"
            "            from . import shm_ipc as _shm_ipc\n"
            "            got = _shm_ipc.read_channel(\n"
            "                path, last_seq=getattr(self, \"_ptr_trail_shm_seq\", None))\n"
            "            if got is not None:\n"
            "                seq, got_data = got\n"
            "                shm_hit = True\n"
            "                if got_data is _shm_ipc.UNCHANGED:\n"
            "                    return\n"
            "                if isinstance(got_data, dict):\n"
            "                    self._ptr_trail_shm_seq = seq\n"
            "                    payload = got_data\n"
            "        except Exception:\n"
            "            shm_hit = False\n"
            "        try:\n"
            "            if not shm_hit:\n"
            "                st = os.stat(path)\n"
            "                fkey = (st.st_mtime_ns, st.st_size)\n"
            "                if fkey == getattr(self, \"_ptr_trail_file_key\", None):\n"
            "                    return\n"
            "                with open(path, \"r\", encoding=\"utf-8\") as fh:\n"
            "                    payload = json.load(fh)\n"
            "                self._ptr_trail_file_key = fkey\n"
            "            if not isinstance(payload, dict):\n"
            "                return\n"
            "            ts = float(payload.get(\"ts\") or 0.0)\n"
            "            raw = payload.get(\"points\") or []\n"
            "        except (OSError, ValueError, TypeError):\n"
            "            return",
        ),
    ]))

    # 10. app/manual_forward.py: 游標交接節流從 1s 放寬到 3s 且座標未變不寫盤
    changed += int(patch_file("app/manual_forward.py", [
        (
            "                if now_m - self._handoff_at >= 1.0:\n"
            "                    self._handoff_at = now_m\n"
            "                    self._save_cursor_handoff()",
            "                if (now_m - self._handoff_at >= 3.0\n"
            "                        and xy != getattr(self, \"_last_handoff_xy\", None)):\n"
            "                    self._handoff_at = now_m\n"
            "                    self._save_cursor_handoff()",
        ),
        (
            "            tmp = path + \".tmp\"\n"
            "            with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "                json.dump(data, fh)\n"
            "            os.replace(tmp, path)",
            "            self._last_handoff_xy = (nx, ny)\n"
            "            tmp = path + \".tmp\"\n"
            "            with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "                json.dump(data, fh)\n"
            "            os.replace(tmp, path)",
        ),
    ]))

    # 11. app/minimap_reference.py: 節流 mtime stat 檢查（每 2s 最多查一次，省去 60fps 下的 120 次/秒 stat）
    changed += int(patch_file("app/minimap_reference.py", [
        (
            "import json\n"
            "import os\n"
            "import sys",
            "import json\n"
            "import os\n"
            "import sys\n"
            "import time",
        ),
        (
            "_CACHE = {\"key\": None, \"obj\": None}\n"
            "\n"
            "\n"
            "def get_reference(map_id: str):\n"
            "    \"\"\"按 map_id 取（并缓存）参考图；换图或参考图重建后自动重新加载。\"\"\"\n"
            "    key = str(map_id or \"\")\n"
            "    if not key:\n"
            "        _CACHE[\"key\"] = None\n"
            "        _CACHE[\"obj\"] = None\n"
            "        return None\n"
            "    if _CACHE[\"key\"] != key:\n"
            "        _CACHE[\"key\"] = key\n"
            "        _CACHE[\"obj\"] = MinimapReference(key)\n"
            "    obj = _CACHE[\"obj\"]\n"
            "    # 参考图被离线重建（同 map_id，文件 mtime 变化）时自动重载，\n"
            "    # 不用重启程序就能吃到新拼出来的参考图\n"
            "    if obj is not None:\n"
            "        try:\n"
            "            png = os.path.join(obj._dir, f\"minimap_ref_{key}.png\")\n"
            "            m = float(os.path.getmtime(png)) if os.path.isfile(png) else 0.0\n"
            "        except OSError:\n"
            "            m = 0.0\n"
            "        if m != obj.mtime:\n"
            "            obj = MinimapReference(key)\n"
            "            _CACHE[\"obj\"] = obj",
            "_CACHE = {\"key\": None, \"obj\": None, \"checked_at\": 0.0}\n"
            "_MTIME_CHECK_INTERVAL_S = 2.0\n"
            "\n"
            "\n"
            "def get_reference(map_id: str):\n"
            "    \"\"\"按 map_id 取（并缓存）参考图；换图或参考图重建后自动重新加载（mtime 2s 限频）。\"\"\"\n"
            "    key = str(map_id or \"\")\n"
            "    if not key:\n"
            "        _CACHE[\"key\"] = None\n"
            "        _CACHE[\"obj\"] = None\n"
            "        _CACHE[\"checked_at\"] = 0.0\n"
            "        return None\n"
            "    now = time.monotonic()\n"
            "    if _CACHE[\"key\"] != key:\n"
            "        _CACHE[\"key\"] = key\n"
            "        _CACHE[\"obj\"] = MinimapReference(key)\n"
            "        _CACHE[\"checked_at\"] = now\n"
            "    obj = _CACHE[\"obj\"]\n"
            "    # 参考图被离线重建（同 map_id，文件 mtime 变化）时自动重载；\n"
            "    # 2s 限频避免 60fps 下每帧都对磁盘做 stat。\n"
            "    if obj is not None and (now - float(_CACHE.get(\"checked_at\") or 0.0)) >= _MTIME_CHECK_INTERVAL_S:\n"
            "        _CACHE[\"checked_at\"] = now\n"
            "        try:\n"
            "            png = os.path.join(obj._dir, f\"minimap_ref_{key}.png\")\n"
            "            m = float(os.path.getmtime(png)) if os.path.isfile(png) else 0.0\n"
            "        except OSError:\n"
            "            m = 0.0\n"
            "        if m != obj.mtime:\n"
            "            obj = MinimapReference(key)\n"
            "            _CACHE[\"obj\"] = obj",
        ),
    ]))

    # 12. examples/demo_follow_me_combat.py: attack_mouse.csv 預設停寫（保留統計與可選開關）
    changed += int(patch_file("examples/demo_follow_me_combat.py", [
        (
            "def _attack_mouse_log(state, mm, kind: str, x0: float, y0: float,\n"
            "                      x1: float, y1: float, dist: float, steps: int,\n"
            "                      dur_ms: float, arrived: bool) -> None:\n"
            "    \"\"\"每次攻击期鼠标动作追加一行 CSV，供事后统计起点/落点/耗时/到位率。\"\"\"\n"
            "    path = _attack_mouse_csv_path()\n"
            "    if not path:\n"
            "        return",
            "def _attack_mouse_log(state, mm, kind: str, x0: float, y0: float,\n"
            "                      x1: float, y1: float, dist: float, steps: int,\n"
            "                      dur_ms: float, arrived: bool) -> None:\n"
            "    \"\"\"攻击期鼠标动作统计；默认不再追加写 outputs/attack_mouse.csv（设 attack_mouse_csv_enabled=True 开启）。\"\"\"\n"
            "    _attack_mouse_stat(state, dist, steps, dur_ms, arrived)\n"
            "    if not bool(CONFIG.get(\"attack_mouse_csv_enabled\", False)):\n"
            "        return\n"
            "    path = _attack_mouse_csv_path()\n"
            "    if not path:\n"
            "        return",
        ),
        (
            "    except Exception:\n"
            "        return\n"
            "    _attack_mouse_stat(state, dist, steps, dur_ms, arrived)",
            "    except Exception:\n"
            "        return",
        ),
    ]))

    # 13. app/main_window.py: 初始化日誌批次寫盤緩衝與 2s 定時器
    changed += int(patch_file("app/main_window.py", [
        (
            "        self._log_module_filter = \"\"\n"
            "        self._log_buffer = deque(maxlen=3000)\n"
            "        self._log_files: dict[str, str] = {}",
            "        self._log_module_filter = \"\"\n"
            "        self._log_buffer = deque(maxlen=3000)\n"
            "        self._log_files: dict[str, str] = {}\n"
            "        self._log_disk_pending: dict[str, list[str]] = {}\n"
            "        self._log_disk_lines = 0\n"
            "        self._log_flush_timer = QTimer(self)\n"
            "        self._log_flush_timer.setInterval(2000)\n"
            "        self._log_flush_timer.timeout.connect(self._flush_log_files)\n"
            "        self._log_flush_timer.start()",
        ),
    ]))

    # 14. app/main_window_io.py: _append_log 改為批次緩衝寫盤 + 運行期 2MB 輪替 + 退出強制 flush
    changed += int(patch_file("app/main_window_io.py", [
        (
            "        # 同步落盘，便于排查（界面看不到日志框时也能取到）\n"
            "        path = getattr(self, \"_log_file\", \"\")\n"
            "        if path:\n"
            "            try:\n"
            "                with open(path, \"a\", encoding=\"utf-8\") as f:\n"
            "                    f.write(line + \"\\n\")\n"
            "            except Exception:\n"
            "                pass\n"
            "        # 按模块单独落盘（logs/modules/*.log）\n"
            "        mpath = getattr(self, \"_log_files\", {}).get(mod, \"\")\n"
            "        if mpath:\n"
            "            try:\n"
            "                with open(mpath, \"a\", encoding=\"utf-8\") as f:\n"
            "                    f.write(line + \"\\n\")\n"
            "            except Exception:\n"
            "                pass",
            "        # 仅在开启「详细日志」或非刷屏行时入队批次落盘（每 2s 或满 64 行统一写一次，\n"
            "        # 不再每行 open/close 两次磁盘文件）\n"
            "        if self._is_verbose_log_enabled() or not self._is_noisy_log_line(line):\n"
            "            pending = getattr(self, \"_log_disk_pending\", None)\n"
            "            if pending is None:\n"
            "                pending = self._log_disk_pending = {}\n"
            "            path = getattr(self, \"_log_file\", \"\")\n"
            "            if path:\n"
            "                pending.setdefault(path, []).append(line)\n"
            "            mpath = getattr(self, \"_log_files\", {}).get(mod, \"\")\n"
            "            if mpath:\n"
            "                pending.setdefault(mpath, []).append(line)\n"
            "            self._log_disk_lines = int(getattr(self, \"_log_disk_lines\", 0)) + 1\n"
            "            if self._log_disk_lines >= 64:\n"
            "                self._flush_log_files()\n"
            "\n"
            "    def _flush_log_files(self) -> None:\n"
            "        \"\"\"把内存日志队列按文件一次性追加落盘，并附带运行期 2MB 自动轮替。\"\"\"\n"
            "        pending = getattr(self, \"_log_disk_pending\", None)\n"
            "        if not pending:\n"
            "            self._log_disk_lines = 0\n"
            "            return\n"
            "        items = list(pending.items())\n"
            "        pending.clear()\n"
            "        self._log_disk_lines = 0\n"
            "        for fpath, lines in items:\n"
            "            if not fpath or not lines:\n"
            "                continue\n"
            "            try:\n"
            "                if os.path.isfile(fpath) and os.path.getsize(fpath) > 2 * 1024 * 1024:\n"
            "                    os.replace(fpath, fpath + \".old\")\n"
            "                with open(fpath, \"a\", encoding=\"utf-8\") as fh:\n"
            "                    fh.write(\"\\n\".join(lines) + \"\\n\")\n"
            "            except Exception:\n"
            "                pass",
        ),
        (
            "        try:\n"
            "            _flush_minimap()\n"
            "        except Exception:\n"
            "            pass\n"
            "        super().closeEvent(event)",
            "        try:\n"
            "            _flush_minimap()\n"
            "        except Exception:\n"
            "            pass\n"
            "        try:\n"
            "            if hasattr(self, \"_log_flush_timer\"):\n"
            "                self._log_flush_timer.stop()\n"
            "            self._flush_log_files()\n"
            "        except Exception:\n"
            "            pass\n"
            "        super().closeEvent(event)",
        ),
    ]))

    return changed


def _ensure_pyside6_stub() -> None:
    """無 GUI 依賴的 CI 環境補上最小 PySide6.QtCore 佔位，以便驗證 app.vitals。"""
    try:
        import PySide6.QtCore  # noqa: F401
        return
    except ImportError:
        pass
    ps6 = types.ModuleType("PySide6")
    qtc = types.ModuleType("PySide6.QtCore")
    qtc.QObject = object
    qtc.Signal = lambda *a, **kw: None
    ps6.QtCore = qtc
    sys.modules["PySide6"] = ps6
    sys.modules["PySide6.QtCore"] = qtc


def run_verify() -> None:
    print("[VERIFY] Running examples/fullmap_motion.py ...")
    subprocess.run([sys.executable, str(ROOT / "examples" / "fullmap_motion.py")], check=True)
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "examples"))
    _ensure_pyside6_stub()
    from app import live_results, minimap_state, shm_ipc, vitals
    import fullmap_p9

    with tempfile.TemporaryDirectory() as td:
        # 1. live_results: SHM 正常時 0 寫盤，退出 flush_now 才寫盤
        p_det = os.path.join(td, "det.json")
        for i in range(5):
            live_results.publish({"seq": i + 1, "ts": time.time(), "detections": []}, p_det)
        assert not os.path.exists(p_det), "live_results should not write JSON when SHM works"
        got = shm_ipc.read_channel(p_det)
        assert got is not None and got[1]["seq"] == 5
        live_results.flush_now(p_det)
        assert os.path.exists(p_det)

        # 2. minimap_state: SHM 正常時 0 寫盤且 MinimapAPI 可讀
        p_mm = os.path.join(td, "mm.json")
        for i in range(5):
            minimap_state.publish((0, 0, 100, 100), (100, 100), [], i + 1, {}, path=p_mm)
        assert not os.path.exists(p_mm), "minimap_state should not write JSON when SHM works"
        snap = minimap_state.MinimapAPI(p_mm).latest(2000)
        assert snap is not None and snap.seq == 5

        # 3. vitals: SHM 正常時 0 寫盤
        p_vit = os.path.join(td, "hpmp.json")
        for i in range(5):
            vitals.write_state({"ts": time.time(), "enabled": True, "hp": {"ok": True, "pct": 80}}, p_vit)
        assert not os.path.exists(p_vit), "vitals should not write JSON when SHM works"
        got_v = shm_ipc.read_channel(p_vit)
        assert got_v is not None and got_v[1]["hp"]["pct"] == 80

        # 4. patrol_path: SHM 正常時 0 寫盤
        class _FakeFsm:
            path = []
            saved_path = []
            edge = None
            target_pid = 9
        st_p9 = {}
        fullmap_p9.publish_patrol_path(st_p9, _FakeFsm(), 3, td)
        p_pat = os.path.join(td, "patrol_path.json")
        assert not os.path.exists(p_pat), "patrol_path should not write JSON when SHM works"
        got_p = shm_ipc.read_channel(p_pat)
        assert got_p is not None and got_p[1]["target_pid"] == 9

        # 5. runtime_demand SHM 互通
        orig_dpath = minimap_state.demand_path
        p_dem = os.path.join(td, "runtime_demand.json")
        minimap_state.demand_path = lambda: p_dem
        try:
            minimap_state._DEMAND_CACHE.update({"at": 0.0, "raw": None, "shm_seq": None})
            assert shm_ipc.write_channel(p_dem, {"minimap_hz": 30.0, "realme_gate": [10.0, 20.0, 50.0, 60.0]}, size=8192)
            assert minimap_state.read_realme_gate() == [10.0, 20.0, 50.0, 60.0]
            assert not os.path.exists(p_dem)
        finally:
            minimap_state.demand_path = orig_dpath
            minimap_state._DEMAND_CACHE.update({"at": 0.0, "raw": None, "shm_seq": None})

    shm_ipc.close_all(True)
    print("[PASS] Zero-disk-IO SHM assertions passed.")


def main() -> None:
    print(f"[ROOT] {ROOT}")
    changed = apply_all()
    print(f"DONE: 14 files checked & compiled ({changed} updated).")
    if "--verify" in sys.argv:
        run_verify()


if __name__ == "__main__":
    main()
