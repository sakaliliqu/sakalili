#!/usr/bin/env python3
"""Patch fullmap patrol to add hot-toggleable 'prefer most mobs in YOLO view' mode.

Default: OFF (fullmap_prefer_most_mobs=False) - preserves existing patrol scoring verbatim.
When ON (hot-toggleable from UI without restarting script):
  1. Feet-on-ground priority: clear live YOLO mobs on current platform first
     (clears stall_origin while waiting; times out with bypass cooldown to prevent stalls).
  2. Most-mobs priority: head directly to the reachable platform with the highest
     live YOLO mob count (ties broken by shortest travel time).
  3. Guardrails: lock-on inertia during transit (no flip-flopping on minor fluctuations
     or off-screen scroll), skip failed/blocked/dynamic platforms, and fall back to
     fullmap patrol scoring when YOLO view has no live mobs.
"""
from __future__ import annotations

import argparse
import py_compile
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PATCHES: list[tuple[Path, list[tuple[str, str]]]] = [
    (
        ROOT / "app" / "key_config.py",
        [
            (
                '    "fullmap_enable_long_drop": True,              # 全图巡路动作开关：允许长落/大跳落\n',
                '    "fullmap_enable_long_drop": True,              # 全图巡路动作开关：允许长落/大跳落\n'
                '    "fullmap_prefer_most_mobs": False,             # 全图巡路：视野怪多优先（默认关闭，支持界面热开关）\n',
            ),
            (
                '        "fullmap_combat_enabled": bool(DEFAULT_KEY_CONFIG["fullmap_combat_enabled"]),\n',
                '        "fullmap_combat_enabled": bool(DEFAULT_KEY_CONFIG["fullmap_combat_enabled"]),\n'
                '        "fullmap_prefer_most_mobs": bool(DEFAULT_KEY_CONFIG["fullmap_prefer_most_mobs"]),\n',
            ),
            (
                '                "fullmap_enable_long_drop", "fullmap_scroll_capture",\n',
                '                "fullmap_enable_long_drop", "fullmap_prefer_most_mobs", "fullmap_scroll_capture",\n',
            ),
        ],
    ),
    (
        ROOT / "app" / "main_window_ui.py",
        [
            (
                '        self.fullmap_combat_check.toggled.connect(self._save_key_config_now)\n'
                '        canvas_form.addRow("巡路战斗", self.fullmap_combat_check)\n',
                '        self.fullmap_combat_check.toggled.connect(self._save_key_config_now)\n'
                '        canvas_form.addRow("巡路战斗", self.fullmap_combat_check)\n\n'
                '        self.fullmap_prefer_most_mobs_check = QCheckBox("视野怪多优先（脚下先清，实时生效）")\n'
                '        self.fullmap_prefer_most_mobs_check.setChecked(\n'
                '            bool(self.key_config.get("fullmap_prefer_most_mobs", False)))\n'
                '        self.fullmap_prefer_most_mobs_check.setToolTip(\n'
                '            "默认关闭（沿用原全图巡路打分）；勾选后立即生效，无需重启脚本：\\n"\n'
                '            "1. 脚下优先：当前平台在 YOLO 视野内有活怪时先清完再离开；\\n"\n'
                '            "2. 怪多优先：直奔 YOLO 视野内活怪最多的可达平台（并列取最近）；\\n"\n'
                '            "3. 防抖护栏：赶路锁定惯性防半路折返，跳过失败/拉黑平台，视野全空自动退回全图巡路。")\n'
                '        self.fullmap_prefer_most_mobs_check.toggled.connect(self._save_key_config_now)\n'
                '        canvas_form.addRow("巡路选台", self.fullmap_prefer_most_mobs_check)\n',
            ),
        ],
    ),
    (
        ROOT / "app" / "main_window_capture.py",
        [
            (
                '            "fullmap_combat_enabled": (\n'
                '                bool(self.fullmap_combat_check.isChecked())\n'
                '                if hasattr(self, "fullmap_combat_check")\n'
                '                else bool(self.key_config.get("fullmap_combat_enabled", True))),\n',
                '            "fullmap_combat_enabled": (\n'
                '                bool(self.fullmap_combat_check.isChecked())\n'
                '                if hasattr(self, "fullmap_combat_check")\n'
                '                else bool(self.key_config.get("fullmap_combat_enabled", True))),\n'
                '            "fullmap_prefer_most_mobs": (\n'
                '                bool(self.fullmap_prefer_most_mobs_check.isChecked())\n'
                '                if hasattr(self, "fullmap_prefer_most_mobs_check")\n'
                '                else bool(self.key_config.get("fullmap_prefer_most_mobs", False))),\n',
            ),
            (
                '            for _attr, _cfg_key in (\n'
                '                ("fullmap_jump_grab_check", "fullmap_enable_jump_grab"),\n'
                '                ("fullmap_rope_jump_check", "fullmap_enable_rope_jump"),\n'
                '                ("fullmap_long_drop_check", "fullmap_enable_long_drop"),\n'
                '            ):\n'
                '                _chk = getattr(self, _attr, None)\n'
                '                if _chk is not None:\n'
                '                    _chk.blockSignals(True)\n'
                '                    _chk.setChecked(bool(data.get(_cfg_key, True)))\n'
                '                    _chk.blockSignals(False)\n',
                '            for _attr, _cfg_key in (\n'
                '                ("fullmap_jump_grab_check", "fullmap_enable_jump_grab"),\n'
                '                ("fullmap_rope_jump_check", "fullmap_enable_rope_jump"),\n'
                '                ("fullmap_long_drop_check", "fullmap_enable_long_drop"),\n'
                '            ):\n'
                '                _chk = getattr(self, _attr, None)\n'
                '                if _chk is not None:\n'
                '                    _chk.blockSignals(True)\n'
                '                    _chk.setChecked(bool(data.get(_cfg_key, True)))\n'
                '                    _chk.blockSignals(False)\n'
                '            _pmm_chk = getattr(self, "fullmap_prefer_most_mobs_check", None)\n'
                '            if _pmm_chk is not None:\n'
                '                _pmm_chk.blockSignals(True)\n'
                '                _pmm_chk.setChecked(bool(data.get("fullmap_prefer_most_mobs", False)))\n'
                '                _pmm_chk.blockSignals(False)\n',
            ),
        ],
    ),
    (
        ROOT / "app" / "main_window_minimap.py",
        [
            (
                '            "fullmap_enable_long_drop": (\n'
                '                bool(self.fullmap_long_drop_check.isChecked())\n'
                '                if hasattr(self, "fullmap_long_drop_check")\n'
                '                else bool(self.key_config.get("fullmap_enable_long_drop", True))),\n'
                '        }\n',
                '            "fullmap_enable_long_drop": (\n'
                '                bool(self.fullmap_long_drop_check.isChecked())\n'
                '                if hasattr(self, "fullmap_long_drop_check")\n'
                '                else bool(self.key_config.get("fullmap_enable_long_drop", True))),\n'
                '            "fullmap_prefer_most_mobs": (\n'
                '                bool(self.fullmap_prefer_most_mobs_check.isChecked())\n'
                '                if hasattr(self, "fullmap_prefer_most_mobs_check")\n'
                '                else bool(self.key_config.get("fullmap_prefer_most_mobs", False))),\n'
                '        }\n',
            ),
        ],
    ),
    (
        ROOT / "examples" / "demo_follow_me_core.py",
        [
            (
                '    "fullmap_combat_enabled": True,\n',
                '    "fullmap_combat_enabled": True,\n'
                '    # 全图巡路 · 视野怪多优先开关（默认 False；支持主界面勾选实时热切换）\n'
                '    "fullmap_prefer_most_mobs": False,\n',
            ),
        ],
    ),
    (
        ROOT / "examples" / "demo_follow_me_config.py",
        [
            (
                '    for _b4f in ("fullmap_combat_enabled", "attack_mouse_enabled",\n'
                '                 "normal_enable", "jc_alert_enabled", "jc_result_esc_enabled"):\n',
                '    for _b4f in ("fullmap_combat_enabled", "fullmap_prefer_most_mobs", "attack_mouse_enabled",\n'
                '                 "normal_enable", "jc_alert_enabled", "jc_result_esc_enabled"):\n',
            ),
        ],
    ),
    (
        ROOT / "examples" / "demo_follow_me_patrol.py",
        [
            (
                '        bool(settings.get("fullmap_enable_long_drop",\n'
                '                          CONFIG.get("fullmap_enable_long_drop", True))),\n'
                '    )\n',
                '        bool(settings.get("fullmap_enable_long_drop",\n'
                '                          CONFIG.get("fullmap_enable_long_drop", True))),\n'
                '    )\n\n\n'
                'def _fullmap_prefer_most_mobs(mm) -> bool:\n'
                '    """读取宿主「视野怪多优先」热开关（默认关闭，切换无需重启脚本）。"""\n'
                '    try:\n'
                '        settings = getattr(mm, "settings", None) or {}\n'
                '    except Exception:\n'
                '        settings = {}\n'
                '    if not isinstance(settings, dict):\n'
                '        settings = {}\n'
                '    val = settings.get("fullmap_prefer_most_mobs",\n'
                '                       CONFIG.get("fullmap_prefer_most_mobs", False))\n'
                '    if isinstance(val, str):\n'
                '        return val.strip().lower() in ("1", "true", "yes", "on")\n'
                '    return bool(val)\n',
            ),
            (
                '    _blk_pids, _blk_lids = _fullmap_selected_blacklist(mm)\n'
                '    state["fullmap_platform_blocked"] = sorted(_blk_pids)\n',
                '    _blk_pids, _blk_lids = _fullmap_selected_blacklist(mm)\n'
                '    state["fullmap_platform_blocked"] = sorted(_blk_pids)\n'
                '    _prefer_most_mobs = _fullmap_prefer_most_mobs(mm)\n'
                '    if state.get("fullmap_prefer_most_mobs") != _prefer_most_mobs:\n'
                '        state["fullmap_prefer_most_mobs"] = _prefer_most_mobs\n'
                '        log("[全图·巡路] 视野怪多优先：%s" % (\n'
                '            "已开启（脚下先清 → 视野怪最多优先 → 全空退回全图）"\n'
                '            if _prefer_most_mobs else "已关闭（恢复默认全图巡路打分）"))\n',
            ),
            (
                '            get_live_mobs=lambda: (\n'
                '                (state.get("combat_live_mobs_by_pid") or {})\n'
                '                if (time.monotonic() - float(state.get("combat_live_mobs_at") or 0.0) <= 1.8)\n'
                '                else {}\n'
                '            ))\n',
                '            get_live_mobs=lambda: (\n'
                '                (state.get("combat_live_mobs_by_pid") or {})\n'
                '                if (time.monotonic() - float(state.get("combat_live_mobs_at") or 0.0) <= 1.8)\n'
                '                else {}\n'
                '            ),\n'
                '            get_prefer_most_mobs=lambda: bool(state.get("fullmap_prefer_most_mobs", False)))\n',
            ),
        ],
    ),
    (
        ROOT / "examples" / "fullmap_patrol_fsm.py",
        [
            (
                '                 non_blocking: bool = False,\n'
                '                 get_live_mobs=None,\n'
                '                 respawn_cd_s: float = 7.5,\n'
                '                 min_platform_width_px: float = 60.0):\n',
                '                 non_blocking: bool = False,\n'
                '                 get_live_mobs=None,\n'
                '                 respawn_cd_s: float = 7.5,\n'
                '                 min_platform_width_px: float = 60.0,\n'
                '                 get_prefer_most_mobs=None,\n'
                '                 local_mob_wait_max_s: float = 2.5):\n',
            ),
            (
                '        self.get_live_mobs = get_live_mobs\n',
                '        self.get_live_mobs = get_live_mobs\n'
                '        self.get_prefer_most_mobs = get_prefer_most_mobs or (lambda: False)\n'
                '        try:\n'
                '            self.local_mob_wait_max_s = max(0.3, float(local_mob_wait_max_s))\n'
                '        except (TypeError, ValueError):\n'
                '            self.local_mob_wait_max_s = 2.5\n'
                '        # 视野怪多优先模式运行态（脚下先清超时/放行、锁定惯性、失败跳过冷却）\n'
                '        self._local_mob_wait_since = None\n'
                '        self._local_mob_wait_pid = None\n'
                '        self._local_mob_hold_until = 0.0\n'
                '        self._local_mob_bypass_pid = None\n'
                '        self._local_mob_bypass_until = 0.0\n'
                '        self._saved_target_from_live = False\n'
                '        self._saved_target_mobs = 0\n'
                '        self._mob_target_cooldown_until: dict = {}\n',
            ),
            (
                '    def _prune_dynamic_nodes(self) -> None:\n',
                '    def _prefer_most_mobs_enabled(self) -> bool:\n'
                '        """读取「视野怪多优先」热开关；默认 False 保持原全图巡路打分。"""\n'
                '        getter = getattr(self, "get_prefer_most_mobs", None)\n'
                '        if callable(getter):\n'
                '            try:\n'
                '                return bool(getter())\n'
                '            except Exception:\n'
                '                return False\n'
                '        return False\n\n'
                '    def _best_target_most_mobs(self, pid, candidates, live_mobs: dict, now: float):\n'
                '        """视野怪多优先选台：按 YOLO 实时活怪数降序直选，并列取路径耗时最短。\n\n'
                '        失败跳过护栏：自动跳过处于失败冷却或最短路径含拉黑/高罚边的平台。\n'
                '        返回 (metric, candidate_pid, path, live_count) 或 None。\n'
                '        """\n'
                '        if not live_mobs:\n'
                '            return None\n'
                '        cand_list = []\n'
                '        seen_c = set()\n'
                '        for c in candidates:\n'
                '            try:\n'
                '                ci = int(c)\n'
                '            except (TypeError, ValueError):\n'
                '                continue\n'
                '            if ci == int(pid) or ci in seen_c:\n'
                '                continue\n'
                '            seen_c.add(ci)\n'
                '            if int(live_mobs.get(ci, 0)) <= 0:\n'
                '                continue\n'
                '            cd_until = float(self._mob_target_cooldown_until.get(ci, 0.0) or 0.0)\n'
                '            if now < cd_until:\n'
                '                continue\n'
                '            if cd_until > 0.0:\n'
                '                self._mob_target_cooldown_until.pop(ci, None)\n'
                '            cand_list.append(ci)\n'
                '        if not cand_list:\n'
                '            return None\n\n'
                '        cur_x = self._cur_world_x()\n'
                '        sp_map = None\n'
                '        if hasattr(self.graph, "shortest_paths_from"):\n'
                '            try:\n'
                '                sp_map = self.graph.shortest_paths_from(\n'
                '                    int(pid), start_x=cur_x, edge_penalty_fn=self._penalty)\n'
                '            except Exception:\n'
                '                sp_map = None\n\n'
                '        ranked = []\n'
                '        for candidate in cand_list:\n'
                '            if sp_map is not None:\n'
                '                hit = sp_map.get(candidate)\n'
                '                if not hit or not hit[2]:\n'
                '                    continue\n'
                '                travel_s = float(hit[0])\n'
                '                path = list(hit[2])\n'
                '            else:\n'
                '                path = self.graph.find_path(pid, candidate, edge_penalty_fn=self._penalty)\n'
                '                if not path:\n'
                '                    continue\n'
                '                travel_s = 0.0\n'
                '                for e in path:\n'
                '                    travel_s += float(getattr(e, "cost", 0.0))\n'
                '            # 失败跳过护栏：路径经过高罚/拉黑边或动态平台时不强冲\n'
                '            if any(int(e.to_id) in self.dynamic_nodes or self._penalty(e) >= 100.0 for e in path):\n'
                '                continue\n'
                '            live = int(live_mobs.get(candidate, 0))\n'
                '            metric = (-live, round(travel_s * 100), candidate)\n'
                '            ranked.append((metric, candidate, path, live))\n'
                '        if not ranked:\n'
                '            return None\n'
                '        ranked.sort(key=lambda item: item[0])\n'
                '        return ranked[0]\n\n'
                '    def _prune_dynamic_nodes(self) -> None:\n',
            ),
            (
                '            # 优先续走攻击中断前保存的原巡路路径（打完怪按原路径继续巡路）\n'
                '            resumed_path = None\n'
                '            _saved_t = self.saved_target_pid\n'
                '            if (_saved_t is not None and int(_saved_t) != pid\n'
                '                    and int(_saved_t) in pool and int(_saved_t) not in self.visited):\n'
                '                # 1) 仍在原路径某个节点上 → 校验剩余边未拉黑/未超罚/无动态平台后再切出续走\n'
                '                for _idx, _e in enumerate(self.saved_path or ()):\n'
                '                    if int(_e.from_id) == pid and int(_e.to_id) in self.graph.nodes:\n'
                '                        _cand = list(self.saved_path[_idx:])\n'
                '                        if (_cand and int(_cand[-1].to_id) == int(_saved_t)\n'
                '                                and all(int(e.to_id) in self.graph.nodes\n'
                '                                        and int(e.to_id) not in self.dynamic_nodes\n'
                '                                        and self._penalty(e) < 100.0\n'
                '                                        for e in _cand)):\n'
                '                            resumed_path = _cand\n'
                '                            break\n'
                '                # 2) 战斗中被打落到路径外 → 仍朝原目标就近重规划\n'
                '                if not resumed_path:\n'
                '                    resumed_path = self._find_path_pos(pid, int(_saved_t))\n'
                '            if resumed_path:\n'
                '                self.target_pid = int(_saved_t)\n'
                '                path = list(resumed_path)\n'
                '                self.saved_path = list(path)\n'
                '            else:\n'
                '                self.saved_target_pid = None\n'
                '                self.saved_path = []\n',
                '            prefer_most = self._prefer_most_mobs_enabled()\n'
                '            if prefer_most:\n'
                '                # ① 脚下有怪先清（只看 YOLO 视野内当前平台活怪；跳过拉黑/动态平台）\n'
                '                local_mobs = (int(live_mobs.get(pid, 0))\n'
                '                              if (pid not in _blocked and pid not in self.dynamic_nodes)\n'
                '                              else 0)\n'
                '                if local_mobs > 0:\n'
                '                    _bypass_ok = (self._local_mob_bypass_pid == pid\n'
                '                                  and now < float(self._local_mob_bypass_until or 0.0))\n'
                '                    if not _bypass_ok:\n'
                '                        if (self._local_mob_wait_since is None\n'
                '                                or self._local_mob_wait_pid != pid):\n'
                '                            self._local_mob_wait_since = now\n'
                '                            self._local_mob_wait_pid = pid\n'
                '                        waited = now - float(self._local_mob_wait_since)\n'
                '                        if waited < self.local_mob_wait_max_s:\n'
                '                            self.stall_origin = None\n'
                '                            self._local_mob_hold_until = now + 0.15\n'
                '                            self._set_phase(\n'
                '                                PatrolPhase.OBSERVE,\n'
                '                                "视野怪多优先：P%d 脚下有怪，先清怪再移动" % pid)\n'
                '                            return\n'
                '                        self._local_mob_bypass_pid = pid\n'
                '                        self._local_mob_bypass_until = now + 3.5\n'
                '                        self._local_mob_wait_since = None\n'
                '                        self.log("· [全图·巡路] 视野怪多优先：P%d 脚下怪等待 %.1fs 未清完，临时放行巡路" % (pid, waited))\n'
                '                else:\n'
                '                    self._local_mob_wait_since = None\n'
                '                    self._local_mob_wait_pid = None\n'
                '            else:\n'
                '                self._local_mob_wait_since = None\n'
                '                self._local_mob_wait_pid = None\n'
                '                self._local_mob_hold_until = 0.0\n'
                '            # 优先续走攻击中断前保存的原巡路路径（打完怪按原路径继续巡路）\n'
                '            resumed_path = None\n'
                '            _saved_t = self.saved_target_pid\n'
                '            _saved_cd = (prefer_most and _saved_t is not None\n'
                '                         and now < float(self._mob_target_cooldown_until.get(int(_saved_t), 0.0) or 0.0))\n'
                '            if (_saved_t is not None and int(_saved_t) != pid and not _saved_cd\n'
                '                    and int(_saved_t) in pool and int(_saved_t) not in self.visited):\n'
                '                # 1) 仍在原路径某个节点上 → 校验剩余边未拉黑/未超罚/无动态平台后再切出续走\n'
                '                for _idx, _e in enumerate(self.saved_path or ()):\n'
                '                    if int(_e.from_id) == pid and int(_e.to_id) in self.graph.nodes:\n'
                '                        _cand = list(self.saved_path[_idx:])\n'
                '                        if (_cand and int(_cand[-1].to_id) == int(_saved_t)\n'
                '                                and all(int(e.to_id) in self.graph.nodes\n'
                '                                        and int(e.to_id) not in self.dynamic_nodes\n'
                '                                        and self._penalty(e) < 100.0\n'
                '                                        for e in _cand)):\n'
                '                            resumed_path = _cand\n'
                '                            break\n'
                '                # 2) 战斗中被打落到路径外 → 仍朝原目标就近重规划\n'
                '                if not resumed_path:\n'
                '                    _replan = self._find_path_pos(pid, int(_saved_t))\n'
                '                    if _replan and (not prefer_most or all(\n'
                '                            int(e.to_id) not in self.dynamic_nodes\n'
                '                            and self._penalty(e) < 100.0 for e in _replan)):\n'
                '                        resumed_path = _replan\n'
                '            if resumed_path and prefer_most and live_mobs:\n'
                '                # 锁定惯性护栏：\n'
                '                # - 原目标是全图兜底(0怪)而视野新出现活怪 → 立刻改去怪最多的活怪台；\n'
                '                # - 原目标是活怪锁定 → 保持惯性不因小幅波动/滑出视野折返，仅当其他可达台\n'
                '                #   活怪数明显反超（>= 原锁定怪数 + 2）才换台。\n'
                '                _live_chk = self._best_target_most_mobs(pid, pool, live_mobs, now)\n'
                '                if not self._saved_target_from_live:\n'
                '                    if _live_chk is not None and int(_live_chk[1]) != int(_saved_t):\n'
                '                        resumed_path = None\n'
                '                else:\n'
                '                    _cur_saved_live = int(live_mobs.get(int(_saved_t), 0))\n'
                '                    if _cur_saved_live > 0:\n'
                '                        self._saved_target_mobs = _cur_saved_live\n'
                '                    _ref_mobs = max(int(self._saved_target_mobs), _cur_saved_live)\n'
                '                    if (_live_chk is not None and int(_live_chk[1]) != int(_saved_t)\n'
                '                            and int(_live_chk[3]) >= _ref_mobs + 2):\n'
                '                        resumed_path = None\n'
                '            if resumed_path:\n'
                '                self.target_pid = int(_saved_t)\n'
                '                path = list(resumed_path)\n'
                '                self.saved_path = list(path)\n'
                '            else:\n'
                '                self.saved_target_pid = None\n'
                '                self.saved_path = []\n'
                '                self._saved_target_from_live = False\n'
                '                self._saved_target_mobs = 0\n'
                '                # ② 视野内怪最多优先（忽略 visited，只受目标池/拉黑/失败冷却约束）\n'
                '                _live_pick = (self._best_target_most_mobs(pid, pool, live_mobs, now)\n'
                '                              if (prefer_most and live_mobs) else None)\n'
                '                if _live_pick is not None:\n'
                '                    _lmetric, _lcid, _lpath, _lcnt = _live_pick\n'
                '                    self._whitelist_stay_logged = False\n'
                '                    self.target_pid = int(_lcid)\n'
                '                    path = list(_lpath)\n'
                '                    self.visited.discard(int(self.target_pid))\n'
                '                    self.saved_target_pid = int(self.target_pid)\n'
                '                    self.saved_path = list(path)\n'
                '                    self._saved_target_from_live = True\n'
                '                    self._saved_target_mobs = int(_lcnt)\n'
                '                    self.log("· [全图·巡路] 视野怪多优先：直奔 P%d（实时活怪×%d）" % (int(_lcid), int(_lcnt)))\n'
                '                else:\n',
            ),
            (
                '                candidates = [p for p in pool if p not in self.visited]\n'
                '                if live_mobs:\n'
                '                    cand_set = set(candidates)\n'
                '                    for p in pool:\n'
                '                        if (p != pid and p not in cand_set\n'
                '                                and live_mobs.get(p, 0) > 0\n'
                '                                and (now - float(self.last_visit_at.get(p, -1e9))) >= 2.5):\n'
                '                            candidates.append(p)\n'
                '                            cand_set.add(p)\n'
                '                if candidates:\n'
                '                    self._whitelist_stay_logged = False\n'
                '                if not candidates:\n'
                '                    if ((len(pool) == 1 and pid in pool)\n'
                '                            or (allowed is not None and not pool)):\n'
                '                        # 仅剩当前这一台（勾选单台或全图仅此一台刷怪）且当前就在该台上：原地驻留 3s 后复检\n'
                '                        self.dwell_until = self._clock() + 3.0\n'
                '                        if not self._whitelist_stay_logged:\n'
                '                            self._whitelist_stay_logged = True\n'
                '                            _stay_msg = (\n'
                '                                "勾选平台仅 %d 个，原地驻留 3s" % len(pool)\n'
                '                                if allowed is not None\n'
                '                                else "刷怪目标平台仅当前 P%d，原地驻留 3s" % pid\n'
                '                            )\n'
                '                            self._set_phase(PatrolPhase.DWELLING, _stay_msg)\n'
                '                        else:\n'
                '                            self.phase = PatrolPhase.DWELLING\n'
                '                            self.phase_at = self._clock()\n'
                '                        return\n'
                '                    self.visited.clear()\n'
                '                    self.visited.add(pid)\n'
                '                    candidates = [p for p in pool if p != pid]\n'
                '                    self.log("[全图·巡路] %s遍历完成，重新开始"\n'
                '                             % ("勾选平台" if allowed is not None else "全图"))\n'
                '                pick = self._best_target(pid, candidates)\n'
                '                if pick is None and len(self.visited) > 1:\n'
                '                    # 剩余未访问平台均不可达（例如地图里存在孤立/无入边平台）：\n'
                '                    # 说明本圈所有可达平台已遍历完毕，立刻清空 visited 开启新一圈巡路，\n'
                '                    # 避免 candidates 非空导致永远进不了重置分支而卡死在 OBSERVE。\n'
                '                    unreach = ",".join("P%d" % p for p in sorted(candidates)[:6])\n'
                '                    self.visited.clear()\n'
                '                    self.visited.add(pid)\n'
                '                    candidates = [p for p in pool if p != pid]\n'
                '                    self.log("[全图·巡路] 剩余未访问平台不可达（%s），开启新一圈遍历"\n'
                '                             % (unreach or "-"))\n'
                '                    pick = self._best_target(pid, candidates) if candidates else None\n'
                '                if pick is None and allowed is not None:\n'
                '                    # 勾选平台全部不可达（被墙/断连）：告警一次，临时退回全图巡路\n'
                '                    signature = tuple(sorted(allowed))\n'
                '                    if self._whitelist_warned != signature:\n'
                '                        self._whitelist_warned = signature\n'
                '                        self.log("⚠️ [全图·巡路] 勾选平台均不可达（%s），临时退回全图巡路"\n'
                '                                 % ",".join("P%d" % p for p in signature))\n'
                '                    candidates = [int(p) for p in self.graph.nodes\n'
                '                                  if int(p) != pid and int(p) not in self.visited\n'
                '                                  and int(p) not in self.dynamic_nodes\n'
                '                                  and int(p) not in _blocked]\n'
                '                    pick = self._best_target(pid, candidates) if candidates else None\n'
                '                    if pick is None:\n'
                '                        candidates = [int(p) for p in self.graph.nodes\n'
                '                                      if int(p) != pid\n'
                '                                      and int(p) not in self.dynamic_nodes\n'
                '                                      and int(p) not in _blocked]\n'
                '                        pick = self._best_target(pid, candidates) if candidates else None\n'
                '                if pick is None:\n'
                '                    # 2026-12-21：不再直接进 RECOVER 三级空转。无可达目标时原地退避\n'
                '                    # NO_REACHABLE_BACKOFF_S 秒再重选并重置恢复等级（退避期内 OBSERVE\n'
                '                    # 不再进 PLAN）；同时清掉停滞基准，避免退避等待被误判「位移停滞」。\n'
                '                    self.recovery_level = 0\n'
                '                    self.recovery_edge = None\n'
                '                    self._level3_zero_drops = 0\n'
                '                    self.stall_origin = None\n'
                '                    _backoff = max(0.5, float(NO_REACHABLE_BACKOFF_S))\n'
                '                    self._no_reachable_until = self._clock() + _backoff\n'
                '                    self._set_phase(PatrolPhase.OBSERVE,\n'
                '                                    "无可达未访问平台，%.1fs 后重选" % _backoff)\n'
                '                    return\n'
                '                _metric, self.target_pid, path = pick\n'
                '                self.visited.discard(int(self.target_pid))\n'
                '                self.saved_target_pid = int(self.target_pid)\n'
                '                self.saved_path = list(path)\n',
                '                    candidates = [p for p in pool if p not in self.visited]\n'
                '                    if live_mobs:\n'
                '                        cand_set = set(candidates)\n'
                '                        for p in pool:\n'
                '                            if (p != pid and p not in cand_set\n'
                '                                    and live_mobs.get(p, 0) > 0\n'
                '                                    and (now - float(self.last_visit_at.get(p, -1e9))) >= 2.5):\n'
                '                                candidates.append(p)\n'
                '                                cand_set.add(p)\n'
                '                    if candidates:\n'
                '                        self._whitelist_stay_logged = False\n'
                '                    if not candidates:\n'
                '                        if ((len(pool) == 1 and pid in pool)\n'
                '                                or (allowed is not None and not pool)):\n'
                '                            # 仅剩当前这一台（勾选单台或全图仅此一台刷怪）且当前就在该台上：原地驻留 3s 后复检\n'
                '                            self.dwell_until = self._clock() + 3.0\n'
                '                            if not self._whitelist_stay_logged:\n'
                '                                self._whitelist_stay_logged = True\n'
                '                                _stay_msg = (\n'
                '                                    "勾选平台仅 %d 个，原地驻留 3s" % len(pool)\n'
                '                                    if allowed is not None\n'
                '                                    else "刷怪目标平台仅当前 P%d，原地驻留 3s" % pid\n'
                '                                )\n'
                '                                self._set_phase(PatrolPhase.DWELLING, _stay_msg)\n'
                '                            else:\n'
                '                                self.phase = PatrolPhase.DWELLING\n'
                '                                self.phase_at = self._clock()\n'
                '                            return\n'
                '                        self.visited.clear()\n'
                '                        self.visited.add(pid)\n'
                '                        candidates = [p for p in pool if p != pid]\n'
                '                        self.log("[全图·巡路] %s遍历完成，重新开始"\n'
                '                                 % ("勾选平台" if allowed is not None else "全图"))\n'
                '                    pick = self._best_target(pid, candidates)\n'
                '                    if pick is None and len(self.visited) > 1:\n'
                '                        # 剩余未访问平台均不可达（例如地图里存在孤立/无入边平台）：\n'
                '                        # 说明本圈所有可达平台已遍历完毕，立刻清空 visited 开启新一圈巡路，\n'
                '                        # 避免 candidates 非空导致永远进不了重置分支而卡死在 OBSERVE。\n'
                '                        unreach = ",".join("P%d" % p for p in sorted(candidates)[:6])\n'
                '                        self.visited.clear()\n'
                '                        self.visited.add(pid)\n'
                '                        candidates = [p for p in pool if p != pid]\n'
                '                        self.log("[全图·巡路] 剩余未访问平台不可达（%s），开启新一圈遍历"\n'
                '                                 % (unreach or "-"))\n'
                '                        pick = self._best_target(pid, candidates) if candidates else None\n'
                '                    if pick is None and allowed is not None:\n'
                '                        # 勾选平台全部不可达（被墙/断连）：告警一次，临时退回全图巡路\n'
                '                        signature = tuple(sorted(allowed))\n'
                '                        if self._whitelist_warned != signature:\n'
                '                            self._whitelist_warned = signature\n'
                '                            self.log("⚠️ [全图·巡路] 勾选平台均不可达（%s），临时退回全图巡路"\n'
                '                                     % ",".join("P%d" % p for p in signature))\n'
                '                        candidates = [int(p) for p in self.graph.nodes\n'
                '                                      if int(p) != pid and int(p) not in self.visited\n'
                '                                      and int(p) not in self.dynamic_nodes\n'
                '                                      and int(p) not in _blocked]\n'
                '                        pick = self._best_target(pid, candidates) if candidates else None\n'
                '                        if pick is None:\n'
                '                            candidates = [int(p) for p in self.graph.nodes\n'
                '                                          if int(p) != pid\n'
                '                                          and int(p) not in self.dynamic_nodes\n'
                '                                          and int(p) not in _blocked]\n'
                '                            pick = self._best_target(pid, candidates) if candidates else None\n'
                '                    if pick is None:\n'
                '                        # 2026-12-21：不再直接进 RECOVER 三级空转。无可达目标时原地退避\n'
                '                        # NO_REACHABLE_BACKOFF_S 秒再重选并重置恢复等级（退避期内 OBSERVE\n'
                '                        # 不再进 PLAN）；同时清掉停滞基准，避免退避等待被误判「位移停滞」。\n'
                '                        self.recovery_level = 0\n'
                '                        self.recovery_edge = None\n'
                '                        self._level3_zero_drops = 0\n'
                '                        self.stall_origin = None\n'
                '                        _backoff = max(0.5, float(NO_REACHABLE_BACKOFF_S))\n'
                '                        self._no_reachable_until = self._clock() + _backoff\n'
                '                        self._set_phase(PatrolPhase.OBSERVE,\n'
                '                                        "无可达未访问平台，%.1fs 后重选" % _backoff)\n'
                '                        return\n'
                '                    _metric, self.target_pid, path = pick\n'
                '                    self.visited.discard(int(self.target_pid))\n'
                '                    self.saved_target_pid = int(self.target_pid)\n'
                '                    self.saved_path = list(path)\n',
            ),
            (
                '                if _fm.EDGE_BLOCK_S > 0 and int(self.failures[key]) >= 2:\n'
                '                    self.edge_block_until[key] = self._clock() + _fm.EDGE_BLOCK_S\n'
                '                    reason += " · 边拉黑%.0fs" % float(_fm.EDGE_BLOCK_S)\n',
                '                if _fm.EDGE_BLOCK_S > 0 and int(self.failures[key]) >= 2:\n'
                '                    self.edge_block_until[key] = self._clock() + _fm.EDGE_BLOCK_S\n'
                '                    reason += " · 边拉黑%.0fs" % float(_fm.EDGE_BLOCK_S)\n'
                '                    # 失败跳过护栏：同边连续失败 ≥2 次时将该目标台放入 30s 怪多优先冷却并解除死磕锁定\n'
                '                    try:\n'
                '                        _fto = int(pending.get("to", -1))\n'
                '                    except (TypeError, ValueError):\n'
                '                        _fto = -1\n'
                '                    if _fto >= 0:\n'
                '                        self._mob_target_cooldown_until[_fto] = self._clock() + 30.0\n'
                '                        if self.saved_target_pid is not None and int(self.saved_target_pid) == _fto:\n'
                '                            self.saved_target_pid = None\n'
                '                            self.saved_path = []\n'
                '                            self._saved_target_from_live = False\n'
                '                            self._saved_target_mobs = 0\n',
            ),
            (
                '        self.node_failures.pop(pid, None)\n'
                '        self.dynamic_nodes.discard(pid)\n',
                '        self.node_failures.pop(pid, None)\n'
                '        self.dynamic_nodes.discard(pid)\n'
                '        self._mob_target_cooldown_until.pop(pid, None)\n',
            ),
            (
                '        if self.saved_target_pid is not None and int(pid) == int(self.saved_target_pid):\n'
                '            self.saved_target_pid = None\n'
                '            self.saved_path = []\n',
                '        if self.saved_target_pid is not None and int(pid) == int(self.saved_target_pid):\n'
                '            self.saved_target_pid = None\n'
                '            self.saved_path = []\n'
                '            self._saved_target_from_live = False\n'
                '            self._saved_target_mobs = 0\n',
            ),
            (
                '        self._combat_since = self._clock()\n'
                '        if self.is_executing_async():\n'
                '            self.cancel_async()\n',
                '        self._combat_since = self._clock()\n'
                '        self._local_mob_wait_since = None\n'
                '        self._local_mob_hold_until = 0.0\n'
                '        if self.is_executing_async():\n'
                '            self.cancel_async()\n',
            ),
            (
                '        self._resume_verify_after_combat()\n'
                '        now = self._clock()\n',
                '        self._resume_verify_after_combat()\n'
                '        self._local_mob_wait_since = None\n'
                '        self._local_mob_hold_until = 0.0\n'
                '        now = self._clock()\n',
            ),
            (
                '            candidates = [p for p in pool if p not in self.visited]\n'
                '            if not candidates:\n'
                '                candidates = [p for p in pool if p != pid]\n'
                '            pick = self._best_target(pid, candidates) if candidates else None\n',
                '            pick = None\n'
                '            if self._prefer_most_mobs_enabled():\n'
                '                _now_p = float(self._clock())\n'
                '                _lm_p = self._query_live_mobs(_now_p)\n'
                '                _lp = self._best_target_most_mobs(pid, pool, _lm_p, _now_p)\n'
                '                if _lp is not None:\n'
                '                    pick = (_lp[0], _lp[1], _lp[2])\n'
                '            if pick is None:\n'
                '                candidates = [p for p in pool if p not in self.visited]\n'
                '                if not candidates:\n'
                '                    candidates = [p for p in pool if p != pid]\n'
                '                pick = self._best_target(pid, candidates) if candidates else None\n',
            ),
            (
                '                # 2026-12-21：无可达未访问平台退避中，等到期再重选（防每拍空转）\n'
                '                if now < float(getattr(self, "_no_reachable_until", 0.0) or 0.0):\n'
                '                    return self.phase\n',
                '                # 2026-12-21：无可达未访问平台退避中，等到期再重选（防每拍空转）\n'
                '                if now < float(getattr(self, "_no_reachable_until", 0.0) or 0.0):\n'
                '                    return self.phase\n'
                '                # 视野怪多优先：脚下有怪先清的短等待窗，清空停滞基准防 3.5s 误判\n'
                '                if now < float(getattr(self, "_local_mob_hold_until", 0.0) or 0.0):\n'
                '                    self.stall_origin = None\n'
                '                    return self.phase\n',
            ),
        ],
    ),
]


def _patch_file(path: Path, replacements: list[tuple[str, str]]) -> bool:
    text = path.read_text(encoding="utf-8")
    changed = False
    for old, new in replacements:
        if old not in text:
            if new in text:
                continue
            raise RuntimeError(f"Anchor not found in {path}: {old[:120]!r}")
        text = text.replace(old, new, 1)
        changed = True
    if changed:
        path.write_text(text, encoding="utf-8")
    return changed


def apply_patch() -> bool:
    any_changed = False
    for path, reps in PATCHES:
        c = _patch_file(path, reps)
        print(f"[{'patched' if c else 'ok'}] {path.relative_to(ROOT)}")
        any_changed = any_changed or c
    return any_changed


def _run_unit_tests() -> None:
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "examples"))
    import fullmap_motion  # noqa: F401 - canonical import order before fullmap_patrol_fsm
    import fullmap_patrol_fsm as fpf
    from app import key_config as kc

    assert kc.DEFAULT_KEY_CONFIG["fullmap_prefer_most_mobs"] is False
    assert kc._coerce(None)["fullmap_prefer_most_mobs"] is False
    assert kc._coerce({"fullmap_prefer_most_mobs": True})["fullmap_prefer_most_mobs"] is True
    assert kc._coerce({"fullmap_prefer_most_mobs": "on"})["fullmap_prefer_most_mobs"] is True

    class _Node:
        def __init__(self, nid, x1, x2, y, spawn=1):
            self.id = nid
            self.x_min = x1
            self.x_max = x2
            self.y = y
            self.spawn_count = spawn

    class _Edge:
        def __init__(self, a, b, cost=1.0, action="DOWN_JUMP"):
            self.from_id = a
            self.to_id = b
            self.cost = cost
            self.action = action
            self.trigger_x = 100.0
            self.takeoff_x = 100.0
            self.target_y = 200.0

    class _Graph:
        def __init__(self):
            self.has_life_data = True
            self.nodes = {
                1: _Node(1, 0, 300, 100, spawn=1),
                2: _Node(2, 0, 300, 200, spawn=1),
                3: _Node(3, 0, 300, 300, spawn=5),
                4: _Node(4, 0, 300, 400, spawn=1),
            }
            self.edges = [
                _Edge(1, 2, 1.0),
                _Edge(2, 3, 2.0),
                _Edge(1, 4, 5.0),
                _Edge(2, 4, 4.0),
                _Edge(3, 1, 1.0),
                _Edge(4, 1, 1.0),
            ]
            self.ladders = []

        def get_outgoing_edges(self, pid):
            return [e for e in self.edges if e.from_id == pid]

        def find_path(self, src, dst, edge_penalty_fn=None, start_x=None):
            import heapq
            pq = [(0.0, src, [])]
            seen = {}
            while pq:
                d, u, p = heapq.heappop(pq)
                if u == dst:
                    return p
                if u in seen and seen[u] <= d:
                    continue
                seen[u] = d
                for e in self.get_outgoing_edges(u):
                    pen = float(edge_penalty_fn(e) or 0.0) if edge_penalty_fn else 0.0
                    heapq.heappush(pq, (d + e.cost + pen, e.to_id, p + [e]))
            return []

    class _Motion:
        def __init__(self):
            self.last_execution = {"ok": True, "landing_seen": True, "dy": 10.0}
            self.last_walk_priority_interrupted = False
            self.speed_pct = 100.0

        def execute_edge(self, edge, **_kw):
            return True

        def stop(self):
            pass

        def micro_unstuck(self, *_a, **_kw):
            pass

    now_box = [100.0]
    prefer_box = [True]
    mobs_box = [{}]
    g = _Graph()
    fsm = fpf.PlatformPatrolFSM(
        g, _Motion(), clock=lambda: now_box[0],
        dwell_sampler=lambda: 0.0,
        get_live_mobs=lambda: dict(mobs_box[0]),
        get_prefer_most_mobs=lambda: prefer_box[0],
        local_mob_wait_max_s=2.0,
    )
    obs = lambda pid: {"platform_id": pid, "world_pos": (100.0, g.nodes[pid].y - 45.0), "on_rope": False}

    # 1. Local mob priority holds at OBSERVE and clears stall_origin
    mobs_box[0] = {1: 2, 4: 5}
    fsm._observe(obs(1))
    fsm.stall_origin = (100.0, 55.0, 99.0)
    fsm._plan()
    assert fsm.phase == fpf.PatrolPhase.OBSERVE, f"Expected OBSERVE hold, got {fsm.phase}"
    assert fsm.stall_origin is None

    # Timeout releases bypass after local_mob_wait_max_s
    now_box[0] += 2.1
    fsm._plan()
    assert fsm.phase == fpf.PatrolPhase.PLAN
    assert fsm.target_pid == 4, f"Expected most-mobs target P4, got P{fsm.target_pid}"
    assert fsm._saved_target_from_live is True and fsm._saved_target_mobs == 5

    # 2. Lock-on inertia: P4 slides out of view, P2 has 3 mobs -> keep P4!
    now_box[0] += 4.0
    mobs_box[0] = {2: 3}
    fsm._observe(obs(1))
    fsm._plan()
    assert fsm.target_pid == 4, f"Expected lock-on inertia to keep P4, got P{fsm.target_pid}"

    # 3. Significantly more mobs (>= locked + 2) breaks inertia
    mobs_box[0] = {2: 7}
    fsm._plan()
    assert fsm.target_pid == 2, f"Expected switch to P2 (7 >= 5+2), got P{fsm.target_pid}"

    # 4. Failure cooldown guardrail skips P2 and picks next highest live-mob platform P3
    fsm._mob_target_cooldown_until[2] = now_box[0] + 30.0
    mobs_box[0] = {2: 7, 3: 4}
    fsm._plan()
    assert fsm.target_pid == 3, f"Expected cooldown skip of P2 -> P3, got P{fsm.target_pid}"

    # 5. Hot toggle OFF falls back cleanly to original scoring
    prefer_box[0] = False
    fsm.saved_target_pid = None
    fsm.saved_path = []
    mobs_box[0] = {1: 3, 2: 1}
    fsm._plan()
    assert fsm.phase == fpf.PatrolPhase.PLAN, "OFF mode must not hold for local mobs"
    print("[OK] Unit tests for prefer-most-mobs FSM & config passed.")


def verify() -> None:
    for path, reps in PATCHES:
        text = path.read_text(encoding="utf-8")
        for _, new in reps:
            if new not in text:
                raise AssertionError(f"Expected snippet missing in {path}: {new[:120]!r}")
        py_compile.compile(str(path), doraise=True)
    _run_unit_tests()
    print("[OK] All 8 files patched, compiled, and verified.")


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
