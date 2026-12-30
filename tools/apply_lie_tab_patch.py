#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测谎页面集成补丁：

1. 主界面右侧新增「测谎页面」标签页，集成低频后台 OpenCV 测谎弹窗检测；
2. 将「自动化」标签页中的 7（脚本桥接）和 8（企业微信通知与测谎录像）移至「测谎页面」；
3. 测谎弹窗命中时支持自动停止或暂停挂机脚本（并可选企业微信提醒 / 本地提示音）；
4. 给「7 · 脚本桥接」增加总开关勾选框：勾选时开启脚本自动连接，未勾选则不启用。
"""

from __future__ import annotations

import py_compile
import sys
from pathlib import Path


def _detect_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here, here.parent, Path.cwd()):
        if (cand / "app" / "key_config.py").is_file() and (cand / "app" / "main_window_ui.py").is_file():
            return cand
    return here.parent


ROOT = _detect_root()


def patch_file(rel: str, replacements: list[tuple[str, str]]) -> bool:
    path = ROOT / rel
    orig = path.read_text(encoding="utf-8")
    text = orig
    for idx, (old, new) in enumerate(replacements, 1):
        if new and new in text and old not in text:
            continue
        if not new and old not in text:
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

    # ------------------------------------------------------------------ #
    # 1. app/key_config.py
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/key_config.py", [
        (
            "    \"bridge_host\": \"127.0.0.1\",\n"
            "    \"bridge_port\": 24910,",
            "    \"bridge_host\": \"127.0.0.1\",\n"
            "    \"bridge_port\": 24910,\n"
            "    \"bridge_auto_connect\": False,      # 脚本桥接总开关：勾选时开启脚本自动连接，未勾选不启用\n"
            "    \"lie_detect_enabled\": True,        # 测谎弹窗检测开关（本地 OpenCV 低频后台线程）\n"
            "    \"lie_detect_loose\": False,         # 测谎弹窗宽松模式（无标题时校验纹理与外框）\n"
            "    \"lie_detect_interval_ms\": 500,     # 测谎弹窗检测间隔（毫秒，默认 500ms = 2 次/秒）\n"
            "    \"lie_detect_action\": \"stop\",       # 命中测谎动作：stop=停止脚本；pause=暂停脚本；alert_only=仅告警\n"
            "    \"lie_detect_wechat\": True,         # 命中测谎弹窗时发企业微信提醒\n"
            "    \"lie_detect_beep\": True,           # 命中测谎弹窗时本地提示音",
        ),
        (
            "        \"bridge_host\": str(DEFAULT_KEY_CONFIG[\"bridge_host\"]),\n"
            "        \"bridge_port\": int(DEFAULT_KEY_CONFIG[\"bridge_port\"]),",
            "        \"bridge_host\": str(DEFAULT_KEY_CONFIG[\"bridge_host\"]),\n"
            "        \"bridge_port\": int(DEFAULT_KEY_CONFIG[\"bridge_port\"]),\n"
            "        \"bridge_auto_connect\": bool(DEFAULT_KEY_CONFIG[\"bridge_auto_connect\"]),\n"
            "        \"lie_detect_enabled\": bool(DEFAULT_KEY_CONFIG[\"lie_detect_enabled\"]),\n"
            "        \"lie_detect_loose\": bool(DEFAULT_KEY_CONFIG[\"lie_detect_loose\"]),\n"
            "        \"lie_detect_interval_ms\": int(DEFAULT_KEY_CONFIG[\"lie_detect_interval_ms\"]),\n"
            "        \"lie_detect_action\": str(DEFAULT_KEY_CONFIG[\"lie_detect_action\"]),\n"
            "        \"lie_detect_wechat\": bool(DEFAULT_KEY_CONFIG[\"lie_detect_wechat\"]),\n"
            "        \"lie_detect_beep\": bool(DEFAULT_KEY_CONFIG[\"lie_detect_beep\"]),",
        ),
        (
            "    for _ef in (\"allow_local_fallback\",\n"
            "                \"hud_mask_enabled\", \"realme_zoom_enabled\",\n"
            "                \"fullmap_enable_jump_grab\", \"fullmap_enable_rope_jump\",\n"
            "                \"fullmap_enable_long_drop\", \"fullmap_scroll_capture\",\n"
            "                \"fullmap_combat_enabled\", \"attack_mouse_enabled\",\n"
            "                \"normal_enable\", \"jc_alert_enabled\", \"jc_result_esc_enabled\",\n"
            "                \"away_alert_enabled\", \"jz_alert_enabled\", \"jc_rec_enabled\"):",
            "    for _ef in (\"allow_local_fallback\",\n"
            "                \"hud_mask_enabled\", \"realme_zoom_enabled\",\n"
            "                \"fullmap_enable_jump_grab\", \"fullmap_enable_rope_jump\",\n"
            "                \"fullmap_enable_long_drop\", \"fullmap_scroll_capture\",\n"
            "                \"fullmap_combat_enabled\", \"attack_mouse_enabled\",\n"
            "                \"normal_enable\", \"jc_alert_enabled\", \"jc_result_esc_enabled\",\n"
            "                \"away_alert_enabled\", \"jz_alert_enabled\", \"jc_rec_enabled\",\n"
            "                \"bridge_auto_connect\", \"lie_detect_enabled\", \"lie_detect_loose\",\n"
            "                \"lie_detect_wechat\", \"lie_detect_beep\"):",
        ),
        (
            "    except (TypeError, ValueError):\n"
            "        out[\"hud_mask_bottom_px\"] = int(DEFAULT_KEY_CONFIG[\"hud_mask_bottom_px\"])\n"
            "    return out",
            "    except (TypeError, ValueError):\n"
            "        out[\"hud_mask_bottom_px\"] = int(DEFAULT_KEY_CONFIG[\"hud_mask_bottom_px\"])\n"
            "    try:\n"
            "        out[\"lie_detect_interval_ms\"] = max(\n"
            "            100, min(5000, int(float(data.get(\"lie_detect_interval_ms\",\n"
            "                                              out[\"lie_detect_interval_ms\"])))))\n"
            "    except (TypeError, ValueError):\n"
            "        pass\n"
            "    _lie_act = str(data.get(\"lie_detect_action\") or out[\"lie_detect_action\"]).strip().lower()\n"
            "    out[\"lie_detect_action\"] = _lie_act if _lie_act in (\"stop\", \"pause\", \"alert_only\") else \"stop\"\n"
            "    return out",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 2. app/script_runner.py: 增加显式 PAUSE / RESUME 接口
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/script_runner.py", [
        (
            "    def toggle_pause(self) -> bool:\n"
            "        \"\"\"H7: 通知运行中的子进程切换人工抢权/暂停状态。\"\"\"\n"
            "        with self._lock:\n"
            "            proc = self._proc\n"
            "        return self._send_control_cmd(proc, \"TOGGLE_PAUSE\")",
            "    def toggle_pause(self) -> bool:\n"
            "        \"\"\"H7: 通知运行中的子进程切换人工抢权/暂停状态。\"\"\"\n"
            "        with self._lock:\n"
            "            proc = self._proc\n"
            "        return self._send_control_cmd(proc, \"TOGGLE_PAUSE\")\n"
            "\n"
            "    def set_paused(self, paused: bool) -> bool:\n"
            "        \"\"\"通过 stdin 控制管道显式暂停或恢复运行中的脚本子进程。\"\"\"\n"
            "        with self._lock:\n"
            "            proc = self._proc\n"
            "        return self._send_control_cmd(proc, \"PAUSE\" if paused else \"RESUME\")",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 3. app/main_window_shared.py: 导出 LieDetectWorker
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_shared.py", [
        (
            "from .vitals import (VitalWorker,\n"
            "                     build_state as build_vital_state,\n"
            "                     write_state as write_vital_state)",
            "from .vitals import (VitalWorker,\n"
            "                     build_state as build_vital_state,\n"
            "                     write_state as write_vital_state)\n"
            "from .lie_detector import LieDetectWorker, detect_dialogs_fullframe",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 4. app/main_window.py: 初始化测谎检测状态与后台线程
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window.py", [
        (
            "        self._vital_log_at: dict[str, float] = {}",
            "        self._vital_log_at: dict[str, float] = {}\n"
            "        # 本地 OpenCV 测谎弹窗检测状态（低频后台线程）\n"
            "        self._lie_last_submit_at = 0.0\n"
            "        self._lie_last_result: dict = {}\n"
            "        self._lie_last_action_at = 0.0\n"
            "        self._lie_last_wechat_at = 0.0\n"
            "        self._lie_last_beep_at = 0.0\n"
            "        self._lie_active = False\n"
            "        self._lie_cost_win = deque(maxlen=20)",
        ),
        (
            "        self._setup_vital_thread()",
            "        self._setup_vital_thread()\n"
            "        self._setup_lie_thread()",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 5. app/main_window_ui.py: 新增「测谎页面」，迁移 7 和 8，增加脚本桥接总开关
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_ui.py", [
        (
            "        tab_auto, page_auto, lay_auto = _make_tab_page()\n"
            "        tab_pub, page_pub, lay_pub = _make_tab_page()",
            "        tab_auto, page_auto, lay_auto = _make_tab_page()\n"
            "        tab_lie, page_lie, lay_lie = _make_tab_page()\n"
            "        tab_pub, page_pub, lay_pub = _make_tab_page()",
        ),
        (
            "        # ---------------- 脚本桥接（TCP NDJSON 服务） ----------------\n"
            "        g_ugp1 = QGroupBox(\"7 · 脚本桥接（TCP NDJSON 服务）\")\n"
            "        v = QVBoxLayout(g_ugp1)\n"
            "        ugp1_form = QFormLayout()",
            "        # ---------------- 测谎弹窗检测（本地 OpenCV） ----------------\n"
            "        g_lie = QGroupBox(\"测谎弹窗检测（本地 OpenCV）\")\n"
            "        v_lie = QVBoxLayout(g_lie)\n"
            "        self.lie_detect_enabled_check = QCheckBox(\"启用测谎弹窗检测（低频后台线程）\")\n"
            "        self.lie_detect_enabled_check.setChecked(\n"
            "            bool(self.key_config.get(\"lie_detect_enabled\", True)))\n"
            "        self.lie_detect_enabled_check.setToolTip(\n"
            "            \"使用独立低频后台线程识别居中测谎/倒计时弹窗（默认 2 次/秒，CPU 占用 <0.5%）；\\n\"\n"
            "            \"UM 正在接管测谎小游戏期间自动休眠。\")\n"
            "        self.lie_detect_enabled_check.toggled.connect(self._on_lie_settings_changed)\n"
            "        v_lie.addWidget(self.lie_detect_enabled_check)\n"
            "\n"
            "        self.lie_detect_loose_check = QCheckBox(\"宽松模式（标题未命中时校验纹理与外框）\")\n"
            "        self.lie_detect_loose_check.setChecked(\n"
            "            bool(self.key_config.get(\"lie_detect_loose\", False)))\n"
            "        self.lie_detect_loose_check.setToolTip(\n"
            "            \"标题模板匹配不到时，允许通过内部纹理复杂度与外框平滑度连续 2 帧确认。\")\n"
            "        self.lie_detect_loose_check.toggled.connect(self._on_lie_settings_changed)\n"
            "        v_lie.addWidget(self.lie_detect_loose_check)\n"
            "\n"
            "        lie_form = QFormLayout()\n"
            "        self.lie_detect_freq_combo = QComboBox()\n"
            "        self.lie_detect_freq_combo.addItem(\"1 次/秒（省电）\", 1000)\n"
            "        self.lie_detect_freq_combo.addItem(\"2 次/秒（推荐）\", 500)\n"
            "        self.lie_detect_freq_combo.addItem(\"4 次/秒（高灵敏）\", 250)\n"
            "        _lie_iv = int(self.key_config.get(\"lie_detect_interval_ms\", 500) or 500)\n"
            "        _lie_iv_idx = self.lie_detect_freq_combo.findData(_lie_iv)\n"
            "        self.lie_detect_freq_combo.setCurrentIndex(_lie_iv_idx if _lie_iv_idx >= 0 else 1)\n"
            "        self.lie_detect_freq_combo.currentIndexChanged.connect(self._on_lie_settings_changed)\n"
            "        lie_form.addRow(\"检测频率\", self.lie_detect_freq_combo)\n"
            "\n"
            "        self.lie_detect_action_combo = QComboBox()\n"
            "        self.lie_detect_action_combo.addItem(\"自动停止挂机脚本（推荐）\", \"stop\")\n"
            "        self.lie_detect_action_combo.addItem(\"自动暂停挂机脚本（F10 通道）\", \"pause\")\n"
            "        self.lie_detect_action_combo.addItem(\"仅告警不停止脚本\", \"alert_only\")\n"
            "        _lie_act = str(self.key_config.get(\"lie_detect_action\", \"stop\") or \"stop\")\n"
            "        _lie_act_idx = self.lie_detect_action_combo.findData(_lie_act)\n"
            "        self.lie_detect_action_combo.setCurrentIndex(_lie_act_idx if _lie_act_idx >= 0 else 0)\n"
            "        self.lie_detect_action_combo.setToolTip(\n"
            "            \"检测到测谎弹窗时对挂机脚本执行的动作：\\n\"\n"
            "            \"- 自动停止：立即终止挂机脚本并释放全部键鼠；\\n\"\n"
            "            \"- 自动暂停：发 PAUSE 暂停挂机并释放键鼠（按 F10 恢复）；\\n\"\n"
            "            \"- 仅告警：只写日志、发通知与提示音。\")\n"
            "        self.lie_detect_action_combo.currentIndexChanged.connect(self._on_lie_settings_changed)\n"
            "        lie_form.addRow(\"命中动作\", self.lie_detect_action_combo)\n"
            "        self._wheel_safe(self.lie_detect_freq_combo, self.lie_detect_action_combo)\n"
            "        v_lie.addLayout(lie_form)\n"
            "\n"
            "        lie_alert_row = QHBoxLayout()\n"
            "        self.lie_detect_wechat_check = QCheckBox(\"企业微信提醒\")\n"
            "        self.lie_detect_wechat_check.setChecked(\n"
            "            bool(self.key_config.get(\"lie_detect_wechat\", True)))\n"
            "        self.lie_detect_wechat_check.toggled.connect(self._on_lie_settings_changed)\n"
            "        self.lie_detect_beep_check = QCheckBox(\"本地提示音\")\n"
            "        self.lie_detect_beep_check.setChecked(\n"
            "            bool(self.key_config.get(\"lie_detect_beep\", True)))\n"
            "        self.lie_detect_beep_check.toggled.connect(self._on_lie_settings_changed)\n"
            "        lie_alert_row.addWidget(self.lie_detect_wechat_check)\n"
            "        lie_alert_row.addWidget(self.lie_detect_beep_check)\n"
            "        lie_alert_row.addStretch(1)\n"
            "        v_lie.addLayout(lie_alert_row)\n"
            "\n"
            "        lie_btn_row = QHBoxLayout()\n"
            "        self.btn_lie_test_now = QPushButton(\"立即检测当前帧\")\n"
            "        self.btn_lie_test_now.setToolTip(\"对当前预览画面跑一次测谎弹窗检测并显示耗时（测试不触发停机/推送）\")\n"
            "        self.btn_lie_test_now.clicked.connect(self._on_lie_test_now)\n"
            "        lie_btn_row.addWidget(self.btn_lie_test_now)\n"
            "        lie_btn_row.addStretch(1)\n"
            "        v_lie.addLayout(lie_btn_row)\n"
            "\n"
            "        self.lie_detect_status_label = QLabel(\"状态：等待画面…\")\n"
            "        self.lie_detect_status_label.setObjectName(\"Hint\")\n"
            "        self.lie_detect_status_label.setWordWrap(True)\n"
            "        v_lie.addWidget(self.lie_detect_status_label)\n"
            "\n"
            "        self.lie_detect_perf_label = QLabel(\"耗时：—\")\n"
            "        self.lie_detect_perf_label.setObjectName(\"Hint\")\n"
            "        self.lie_detect_perf_label.setWordWrap(True)\n"
            "        v_lie.addWidget(self.lie_detect_perf_label)\n"
            "        lay_lie.addWidget(g_lie)\n"
            "\n"
            "        # ---------------- 脚本桥接（TCP NDJSON 服务） ----------------\n"
            "        g_ugp1 = QGroupBox(\"7 · 脚本桥接（TCP NDJSON 服务）\")\n"
            "        v = QVBoxLayout(g_ugp1)\n"
            "        self.ugp1_auto_connect_check = QCheckBox(\"启用脚本桥接（开启脚本时自动连接）\")\n"
            "        self.ugp1_auto_connect_check.setChecked(\n"
            "            bool(self.key_config.get(\"bridge_auto_connect\", False)))\n"
            "        self.ugp1_auto_connect_check.setToolTip(\n"
            "            \"勾选后：开启挂机脚本或点击「运行」时自动启动脚本桥接监听；\\n\"\n"
            "            \"不勾选：完全不启用脚本桥接，开启脚本也不连接（取消勾选会立即停止当前监听）。\")\n"
            "        self.ugp1_auto_connect_check.toggled.connect(self._on_ugp1_auto_connect_changed)\n"
            "        v.addWidget(self.ugp1_auto_connect_check)\n"
            "        ugp1_form = QFormLayout()",
        ),
        (
            "        v.addWidget(ugp1_hint)\n"
            "        lay_auto.addWidget(g_ugp1)",
            "        v.addWidget(ugp1_hint)\n"
            "        lay_lie.addWidget(g_ugp1)",
        ),
        (
            "        v_ntf.addLayout(ntf_form)\n"
            "        lay_auto.addWidget(g_notify)",
            "        v_ntf.addLayout(ntf_form)\n"
            "        lay_lie.addWidget(g_notify)",
        ),
        (
            "        for _lay in (lay_screen, lay_canvas, lay_keys, lay_auto, lay_pub):\n"
            "            _lay.addStretch(1)\n"
            "        self.right_tabs = QTabWidget()\n"
            "        self.right_tabs.addTab(tab_screen, \"屏幕与识别\")\n"
            "        self.right_tabs.addTab(tab_canvas, \"画布视图\")\n"
            "        self.right_tabs.addTab(tab_keys, \"按键\")\n"
            "        self.right_tabs.addTab(tab_auto, \"自动化\")\n"
            "        self.right_tabs.addTab(tab_pub, \"发布LKVM\")",
            "        for _lay in (lay_screen, lay_canvas, lay_keys, lay_auto, lay_lie, lay_pub):\n"
            "            _lay.addStretch(1)\n"
            "        self.right_tabs = QTabWidget()\n"
            "        self.right_tabs.addTab(tab_screen, \"屏幕与识别\")\n"
            "        self.right_tabs.addTab(tab_canvas, \"画布视图\")\n"
            "        self.right_tabs.addTab(tab_keys, \"按键\")\n"
            "        self.right_tabs.addTab(tab_auto, \"自动化\")\n"
            "        self.right_tabs.addTab(tab_lie, \"测谎页面\")\n"
            "        self.right_tabs.addTab(tab_pub, \"发布LKVM\")",
        ),
        (
            "        _pages = (page_screen, page_canvas, page_keys, page_auto, page_pub)",
            "        _pages = (page_screen, page_canvas, page_keys, page_auto, page_lie, page_pub)",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 6. app/main_window_capture.py: 采集新配置、入帧投递测谎线程、桥接开关联动
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_capture.py", [
        (
            "            \"bridge_port\": (int(self.ugp1_port_spin.value())\n"
            "                            if hasattr(self, \"ugp1_port_spin\")\n"
            "                            else int(self.key_config.get(\"bridge_port\")\n"
            "                                     or BRIDGE_DEFAULT_PORT)),",
            "            \"bridge_port\": (int(self.ugp1_port_spin.value())\n"
            "                            if hasattr(self, \"ugp1_port_spin\")\n"
            "                            else int(self.key_config.get(\"bridge_port\")\n"
            "                                     or BRIDGE_DEFAULT_PORT)),\n"
            "            \"bridge_auto_connect\": (\n"
            "                bool(self.ugp1_auto_connect_check.isChecked())\n"
            "                if hasattr(self, \"ugp1_auto_connect_check\")\n"
            "                else bool(self.key_config.get(\"bridge_auto_connect\", False))),\n"
            "            \"lie_detect_enabled\": (\n"
            "                bool(self.lie_detect_enabled_check.isChecked())\n"
            "                if hasattr(self, \"lie_detect_enabled_check\")\n"
            "                else bool(self.key_config.get(\"lie_detect_enabled\", True))),\n"
            "            \"lie_detect_loose\": (\n"
            "                bool(self.lie_detect_loose_check.isChecked())\n"
            "                if hasattr(self, \"lie_detect_loose_check\")\n"
            "                else bool(self.key_config.get(\"lie_detect_loose\", False))),\n"
            "            \"lie_detect_interval_ms\": (\n"
            "                int(self.lie_detect_freq_combo.currentData() or 500)\n"
            "                if hasattr(self, \"lie_detect_freq_combo\")\n"
            "                else int(self.key_config.get(\"lie_detect_interval_ms\", 500) or 500)),\n"
            "            \"lie_detect_action\": (\n"
            "                str(self.lie_detect_action_combo.currentData() or \"stop\")\n"
            "                if hasattr(self, \"lie_detect_action_combo\")\n"
            "                else str(self.key_config.get(\"lie_detect_action\", \"stop\") or \"stop\")),\n"
            "            \"lie_detect_wechat\": (\n"
            "                bool(self.lie_detect_wechat_check.isChecked())\n"
            "                if hasattr(self, \"lie_detect_wechat_check\")\n"
            "                else bool(self.key_config.get(\"lie_detect_wechat\", True))),\n"
            "            \"lie_detect_beep\": (\n"
            "                bool(self.lie_detect_beep_check.isChecked())\n"
            "                if hasattr(self, \"lie_detect_beep_check\")\n"
            "                else bool(self.key_config.get(\"lie_detect_beep\", True))),",
        ),
        (
            "        if self.detect_auto_check.isChecked():\n"
            "            self._maybe_auto_detect()",
            "        try:\n"
            "            self._maybe_lie_detect(frame)\n"
            "        except Exception as exc:  # noqa: BLE001 - 测谎检测异常不影响主识别\n"
            "            if not getattr(self, \"_lie_submit_err_logged\", False):\n"
            "                self._lie_submit_err_logged = True\n"
            "                self._log_script(f\"[测谎检测] 提交异常（忽略）：{exc}\")\n"
            "        if self.detect_auto_check.isChecked():\n"
            "            self._maybe_auto_detect()",
        ),
        (
            "    def _update_ugp1_buttons(self) -> None:\n"
            "        listening = bool(self.ugp1.running)\n"
            "        self.btn_ugp1_listen.setEnabled(not listening)\n"
            "        self.btn_ugp1_stop.setEnabled(listening)",
            "    def _update_ugp1_buttons(self) -> None:\n"
            "        listening = bool(self.ugp1.running)\n"
            "        enabled = self._bridge_enabled()\n"
            "        self.btn_ugp1_listen.setEnabled(enabled and not listening)\n"
            "        self.btn_ugp1_stop.setEnabled(listening)",
        ),
        (
            "    def _connect_ugp1(self) -> None:\n"
            "        if self.ugp1.running:\n"
            "            return",
            "    def _connect_ugp1(self) -> None:\n"
            "        if not self._bridge_enabled():\n"
            "            self._log_script(\"[桥接] 未勾选「启用脚本桥接」，不启动监听\")\n"
            "            self._update_ugp1_buttons()\n"
            "            return\n"
            "        if self.ugp1.running:\n"
            "            return",
        ),
        (
            "    def _on_ugp1_mouse_output_changed(self, checked: bool) -> None:\n"
            "        \"\"\"鼠标输出开关：立即作用于桥接（运行中生效）并落盘。\"\"\"\n"
            "        if hasattr(self, \"ugp1\"):\n"
            "            self.ugp1.set_mouse_output(bool(checked))\n"
            "        self._save_key_config_now()",
            "    def _on_ugp1_auto_connect_changed(self, checked: bool) -> None:\n"
            "        \"\"\"脚本桥接总开关：未勾选时不启用；取消勾选时若正在监听则立即停止。\"\"\"\n"
            "        self._save_key_config_now()\n"
            "        if not checked and hasattr(self, \"ugp1\") and (\n"
            "                self.ugp1.running or self.ugp1.state != \"disconnected\"):\n"
            "            self._disconnect_ugp1()\n"
            "            self._log_script(\"[桥接] 已取消勾选「启用脚本桥接」，已停止当前监听\")\n"
            "        else:\n"
            "            self._log_script(\n"
            "                \"[桥接] 已启用脚本桥接（开启脚本时自动连接）\"\n"
            "                if checked else\n"
            "                \"[桥接] 已停用脚本桥接（开启脚本时不连接）\")\n"
            "        self._update_ugp1_buttons()\n"
            "\n"
            "    def _on_ugp1_mouse_output_changed(self, checked: bool) -> None:\n"
            "        \"\"\"鼠标输出开关：立即作用于桥接（运行中生效）并落盘。\"\"\"\n"
            "        if hasattr(self, \"ugp1\"):\n"
            "            self.ugp1.set_mouse_output(bool(checked))\n"
            "        self._save_key_config_now()",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 7. app/main_window_script.py: 测谎线程 + 命中停/暂停脚本 + 桥接开关门控
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_script.py", [
        (
            "        # 启动即发布一次（enabled/区域状态），避免脚本读到上一次运行残留的旧状态\n"
            "        self._publish_vital_state()",
            "        # 启动即发布一次（enabled/区域状态），避免脚本读到上一次运行残留的旧状态\n"
            "        self._publish_vital_state()\n"
            "\n"
            "    # ---------------------- 测谎弹窗检测（本地 OpenCV） --------------------- #\n"
            "    def _setup_lie_thread(self) -> None:\n"
            "        self.lie_thread = QThread(self)\n"
            "        self.lie_worker = LieDetectWorker()\n"
            "        self.lie_worker.moveToThread(self.lie_thread)\n"
            "        self.lie_thread.started.connect(self.lie_worker.run)\n"
            "        self.lie_worker.updated.connect(self._on_lie_detected)\n"
            "        self.lie_worker.warning.connect(self._log_script)\n"
            "        self.lie_thread.start()\n"
            "        self._refresh_lie_status_idle()\n"
            "\n"
            "    def _lie_detect_enabled(self) -> bool:\n"
            "        chk = getattr(self, \"lie_detect_enabled_check\", None)\n"
            "        if chk is not None:\n"
            "            return bool(chk.isChecked())\n"
            "        return bool(self.key_config.get(\"lie_detect_enabled\", True))\n"
            "\n"
            "    def _lie_detect_interval_s(self) -> float:\n"
            "        combo = getattr(self, \"lie_detect_freq_combo\", None)\n"
            "        if combo is not None:\n"
            "            ms = int(combo.currentData() or 500)\n"
            "        else:\n"
            "            ms = int(self.key_config.get(\"lie_detect_interval_ms\", 500) or 500)\n"
            "        return max(0.1, min(5.0, ms / 1000.0))\n"
            "\n"
            "    def _lie_detect_frame_crop(self, frame):\n"
            "        if frame is None or getattr(frame, \"size\", 0) == 0:\n"
            "            return None\n"
            "        if self.capture_source in (\"camera\", \"lkvm\") and self.region:\n"
            "            fh, fw = int(frame.shape[0]), int(frame.shape[1])\n"
            "            rx, ry, rw, rh = (int(v) for v in self.region[:4])\n"
            "            rx = max(0, min(rx, max(0, fw - 1)))\n"
            "            ry = max(0, min(ry, max(0, fh - 1)))\n"
            "            rw = max(1, min(rw, fw - rx))\n"
            "            rh = max(1, min(rh, fh - ry))\n"
            "            if (rx, ry, rw, rh) != (0, 0, fw, fh) and rw >= 64 and rh >= 64:\n"
            "                return frame[ry:ry + rh, rx:rx + rw]\n"
            "        return frame\n"
            "\n"
            "    def _maybe_lie_detect(self, frame, *, manual: bool = False) -> None:\n"
            "        worker = getattr(self, \"lie_worker\", None)\n"
            "        if worker is None or frame is None:\n"
            "            return\n"
            "        if not manual and not self._lie_detect_enabled():\n"
            "            return\n"
            "        now = time.monotonic()\n"
            "        if not manual:\n"
            "            if now - float(getattr(self, \"_lie_last_submit_at\", 0.0)) < self._lie_detect_interval_s():\n"
            "                return\n"
            "        self._lie_last_submit_at = now\n"
            "        crop = self._lie_detect_frame_crop(frame)\n"
            "        if crop is None:\n"
            "            return\n"
            "        loose = bool(\n"
            "            self.lie_detect_loose_check.isChecked()\n"
            "            if hasattr(self, \"lie_detect_loose_check\")\n"
            "            else self.key_config.get(\"lie_detect_loose\", False))\n"
            "        worker.submit(crop, loose_popup=loose, manual=manual, color_order=\"RGB\")\n"
            "\n"
            "    def _on_lie_test_now(self) -> None:\n"
            "        if self.frame is None:\n"
            "            self._log_script(\"[测谎检测] 当前没有可用画面，请先启动预览或选择抓取源\")\n"
            "            if hasattr(self, \"lie_detect_status_label\"):\n"
            "                self.lie_detect_status_label.setText(\"状态：无可用画面\")\n"
            "            return\n"
            "        self._maybe_lie_detect(self.frame, manual=True)\n"
            "\n"
            "    def _refresh_lie_status_idle(self) -> None:\n"
            "        lbl = getattr(self, \"lie_detect_status_label\", None)\n"
            "        if lbl is None:\n"
            "            return\n"
            "        if not self._lie_detect_enabled():\n"
            "            lbl.setText(\"状态：未启用（勾选上方开关开启后台低频检测）\")\n"
            "        else:\n"
            "            lbl.setText(\"状态：监控中（等待画面…）\")\n"
            "\n"
            "    def _on_lie_settings_changed(self, *_args) -> None:\n"
            "        self._save_key_config_now()\n"
            "        worker = getattr(self, \"lie_worker\", None)\n"
            "        if worker is not None:\n"
            "            worker.reset_streak()\n"
            "        self._lie_active = False\n"
            "        self._refresh_lie_status_idle()\n"
            "\n"
            "    def _play_lie_beep(self) -> None:\n"
            "        def _run() -> None:\n"
            "            try:\n"
            "                import winsound\n"
            "                for _ in range(2):\n"
            "                    winsound.Beep(1180, 220)\n"
            "                    time.sleep(0.08)\n"
            "                return\n"
            "            except Exception:\n"
            "                pass\n"
            "            try:\n"
            "                QApplication.beep()\n"
            "            except Exception:\n"
            "                pass\n"
            "        threading.Thread(target=_run, daemon=True, name=\"lie-beep\").start()\n"
            "\n"
            "    def _on_lie_detected(self, res: dict) -> None:\n"
            "        if not isinstance(res, dict):\n"
            "            return\n"
            "        self._lie_last_result = res\n"
            "        cost_ms = float(res.get(\"cost_ms\", 0.0) or 0.0)\n"
            "        win = getattr(self, \"_lie_cost_win\", None)\n"
            "        if win is not None:\n"
            "            win.append(cost_ms)\n"
            "            avg_ms = sum(win) / len(win)\n"
            "        else:\n"
            "            avg_ms = cost_ms\n"
            "        sz = res.get(\"analysis_size\") or (0, 0)\n"
            "        if hasattr(self, \"lie_detect_perf_label\"):\n"
            "            hz = 1.0 / max(0.1, self._lie_detect_interval_s())\n"
            "            self.lie_detect_perf_label.setText(\n"
            "                f\"耗时：本次 {cost_ms:.1f} ms · 近 {len(win) if win else 1} 次均 {avg_ms:.1f} ms\"\n"
            "                f\"（分析 {sz[0]}×{sz[1]} @ {hz:.0f} 次/秒）\")\n"
            "        manual = bool(res.get(\"manual\", False))\n"
            "        detected = bool(res.get(\"detected\", False))\n"
            "        confirmed = bool(res.get(\"confirmed\", False))\n"
            "        label = str(res.get(\"label\") or \"无\")\n"
            "        now_str = time.strftime(\"%H:%M:%S\")\n"
            "        if hasattr(self, \"lie_detect_status_label\"):\n"
            "            if detected:\n"
            "                tag = \"测试命中\" if manual else (\"已确认告警\" if confirmed else \"待确认\")\n"
            "                self.lie_detect_status_label.setText(f\"状态：⚠ {label}（{tag} · {now_str}）\")\n"
            "            elif manual:\n"
            "                self.lie_detect_status_label.setText(f\"状态：测试未发现测谎弹窗（{now_str}）\")\n"
            "            elif self._lie_detect_enabled():\n"
            "                self.lie_detect_status_label.setText(f\"状态：监控中 · 正常（{now_str}）\")\n"
            "            else:\n"
            "                self.lie_detect_status_label.setText(\"状态：未启用\")\n"
            "        if manual:\n"
            "            self._log_script(\n"
            "                f\"[测谎检测] 手动检测结果：{label if detected else '未命中'}\"\n"
            "                f\"（耗时 {cost_ms:.1f} ms，测试模式不触发停机/推送）\")\n"
            "            return\n"
            "        if not self._lie_detect_enabled():\n"
            "            return\n"
            "        if confirmed:\n"
            "            was_active = bool(getattr(self, \"_lie_active\", False))\n"
            "            self._lie_active = True\n"
            "            self._handle_lie_confirmed(res, first_edge=not was_active)\n"
            "        else:\n"
            "            if getattr(self, \"_lie_active\", False):\n"
            "                self._lie_active = False\n"
            "                self._log_script(\"[测谎检测] 测谎弹窗已消失，恢复正常监控\")\n"
            "\n"
            "    def _handle_lie_confirmed(self, res: dict, first_edge: bool = True) -> None:\n"
            "        now = time.monotonic()\n"
            "        label = str(res.get(\"label\") or \"测谎弹窗\")\n"
            "        action = (str(self.lie_detect_action_combo.currentData() or \"stop\")\n"
            "                  if hasattr(self, \"lie_detect_action_combo\")\n"
            "                  else str(self.key_config.get(\"lie_detect_action\", \"stop\") or \"stop\"))\n"
            "        if first_edge:\n"
            "            self._log_script(f\"[测谎检测] ⚠ 确认命中：{label}（耗时 {res.get('cost_ms', 0):.1f} ms）\")\n"
            "        # 自动停止或暂停挂机脚本（带 3s 冷却防止连续帧重复动作）\n"
            "        if self.script_runner.running and (now - float(getattr(self, \"_lie_last_action_at\", 0.0)) >= 3.0):\n"
            "            if action == \"stop\":\n"
            "                self._lie_last_action_at = now\n"
            "                self._log_script(f\"[测谎检测] 命中 {label} → 自动停止挂机脚本\")\n"
            "                self._stop_script()\n"
            "            elif action == \"pause\":\n"
            "                self._lie_last_action_at = now\n"
            "                ok = self.script_runner.set_paused(True)\n"
            "                self._log_script(\n"
            "                    f\"[测谎检测] 命中 {label} → 已自动暂停挂机脚本（按 F10 恢复）\"\n"
            "                    if ok else\n"
            "                    f\"[测谎检测] 命中 {label} → 暂停指令发送失败，改用停止脚本\")\n"
            "                if not ok:\n"
            "                    self._stop_script()\n"
            "        # 本地提示音（5s 冷却）\n"
            "        beep_on = bool(\n"
            "            self.lie_detect_beep_check.isChecked()\n"
            "            if hasattr(self, \"lie_detect_beep_check\")\n"
            "            else self.key_config.get(\"lie_detect_beep\", True))\n"
            "        if beep_on and (now - float(getattr(self, \"_lie_last_beep_at\", 0.0)) >= 5.0):\n"
            "            self._lie_last_beep_at = now\n"
            "            self._play_lie_beep()\n"
            "        # 企业微信提醒（30s 冷却，复用异步通道不卡 UI）\n"
            "        wx_on = bool(\n"
            "            self.lie_detect_wechat_check.isChecked()\n"
            "            if hasattr(self, \"lie_detect_wechat_check\")\n"
            "            else self.key_config.get(\"lie_detect_wechat\", True))\n"
            "        if wx_on and (now - float(getattr(self, \"_lie_last_wechat_at\", 0.0)) >= 30.0):\n"
            "            self._lie_last_wechat_at = now\n"
            "            act_txt = {\"stop\": \"已自动停止挂机脚本\", \"pause\": \"已自动暂停挂机脚本\"}.get(action, \"仅告警\")\n"
            "            self._notify_ugp1_async(f\"⚠ 检测到{label}（{act_txt}）\", \"[测谎检测]\")",
        ),
        (
            "    def _prepare_link(self) -> None:\n"
            "        \"\"\"「运行」= 只做链路准备：启动桥接监听 + 主程序执行插件指令。\n"
            "\n"
            "        不启动挂机脚本、不触发识别；串口只在真正收到 move_px/click 时才懒打开。\n"
            "        转发归属切到主程序，脚本运行时会再切回脚本。\n"
            "        \"\"\"\n"
            "        self._stop_all_active = False     # 用户重新开始：允许转发回调恢复\n"
            "        # 转发前提：鼠标输出总开关必须开启；未勾选时自动勾上并记录\n"
            "        if hasattr(self, \"ugp1_mouse_output_check\") \\\n"
            "                and not self.ugp1_mouse_output_check.isChecked():\n"
            "            self.ugp1_mouse_output_check.setChecked(True)\n"
            "            self._log_script(\"[链路] 已自动勾选「鼠标输出」以执行插件指令\")\n"
            "        self._auto_connect_ugp1()\n"
            "        if hasattr(self, \"ugp1\"):\n"
            "            self.ugp1.set_mouse_forward(True)\n"
            "        self._log_script(\n"
            "            \"[链路] 已准备：桥接监听中，插件 move_px/click 由主程序执行（脚本未运行）\")\n"
            "\n"
            "    def _run_link(self) -> None:\n"
            "        \"\"\"点「运行」：只准备链路，不启动脚本、不做识别。\"\"\"\n"
            "        self._prepare_link()\n"
            "        self.statusBar().showMessage(\n"
            "            \"链路已准备：插件指令由主程序执行；勾选「开始挂机」才启动脚本\")",
            "    def _bridge_enabled(self) -> bool:\n"
            "        \"\"\"脚本桥接总开关：未勾选时不启用、开启脚本也不自动连接。\"\"\"\n"
            "        chk = getattr(self, \"ugp1_auto_connect_check\", None)\n"
            "        if chk is not None:\n"
            "            return bool(chk.isChecked())\n"
            "        return bool(self.key_config.get(\"bridge_auto_connect\", False))\n"
            "\n"
            "    def _prepare_link(self) -> bool:\n"
            "        \"\"\"「运行」= 只做链路准备：启动桥接监听 + 主程序执行插件指令。\n"
            "\n"
            "        不启动挂机脚本、不触发识别；串口只在真正收到 move_px/click 时才懒打开。\n"
            "        转发归属切到主程序，脚本运行时会再切回脚本。\n"
            "        \"\"\"\n"
            "        self._stop_all_active = False     # 用户重新开始：允许转发回调恢复\n"
            "        if not self._bridge_enabled():\n"
            "            self._log_script(\"[桥接] 未勾选「启用脚本桥接」，不启用桥接监听\")\n"
            "            return False\n"
            "        # 转发前提：鼠标输出总开关必须开启；未勾选时自动勾上并记录\n"
            "        if hasattr(self, \"ugp1_mouse_output_check\") \\\n"
            "                and not self.ugp1_mouse_output_check.isChecked():\n"
            "            self.ugp1_mouse_output_check.setChecked(True)\n"
            "            self._log_script(\"[链路] 已自动勾选「鼠标输出」以执行插件指令\")\n"
            "        self._auto_connect_ugp1()\n"
            "        if hasattr(self, \"ugp1\"):\n"
            "            self.ugp1.set_mouse_forward(True)\n"
            "        self._log_script(\n"
            "            \"[链路] 已准备：桥接监听中，插件 move_px/click 由主程序执行（脚本未运行）\")\n"
            "        return True\n"
            "\n"
            "    def _run_link(self) -> None:\n"
            "        \"\"\"点「运行」：只准备链路，不启动脚本、不做识别。\"\"\"\n"
            "        if self._prepare_link():\n"
            "            self.statusBar().showMessage(\n"
            "                \"链路已准备：插件指令由主程序执行；勾选「开始挂机」才启动脚本\")\n"
            "        else:\n"
            "            self.statusBar().showMessage(\n"
            "                \"未勾选「启用脚本桥接」（可在「测谎页面」勾选），桥接未启动\")",
        ),
        (
            "        self._prepare_link()\n"
            "        # 转发交给脚本：先关主程序转发，等上一次停机/急停后台补发彻底结束，再主动释放串口，避免与脚本抢 COM 口\n"
            "        if hasattr(self, \"ugp1\"):\n"
            "            self.ugp1.set_mouse_forward(False)",
            "        bridge_on = self._prepare_link()\n"
            "        # 转发交给脚本：先关主程序转发，等上一次停机/急停后台补发彻底结束，再主动释放串口，避免与脚本抢 COM 口\n"
            "        if bridge_on and hasattr(self, \"ugp1\"):\n"
            "            self.ugp1.set_mouse_forward(False)",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 8. app/main_window_io.py: 日志分类 + 关窗清理测谎线程
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_io.py", [
        (
            "                     \"安全区\", \"离区提醒\"):",
            "                     \"安全区\", \"离区提醒\", \"测谎检测\", \"测谎\"):",
        ),
        (
            "        try:\n"
            "            self.vital_worker.shutdown()\n"
            "            self.vital_thread.quit()\n"
            "            self.vital_thread.wait(1000)\n"
            "        except Exception:\n"
            "            pass",
            "        try:\n"
            "            self.vital_worker.shutdown()\n"
            "            self.vital_thread.quit()\n"
            "            self.vital_thread.wait(1000)\n"
            "        except Exception:\n"
            "            pass\n"
            "        try:\n"
            "            if hasattr(self, \"lie_worker\"):\n"
            "                self.lie_worker.shutdown()\n"
            "            if hasattr(self, \"lie_thread\"):\n"
            "                self.lie_thread.quit()\n"
            "                self.lie_thread.wait(1000)\n"
            "        except Exception:\n"
            "            pass",
        ),
    ]))

    return changed


def run_verify() -> None:
    for rel in (
        "app/lie_detector.py",
        "app/key_config.py",
        "app/script_runner.py",
        "app/main_window_shared.py",
        "app/main_window.py",
        "app/main_window_ui.py",
        "app/main_window_capture.py",
        "app/main_window_script.py",
        "app/main_window_io.py",
    ):
        py_compile.compile(str(ROOT / rel), doraise=True)

    sys.path.insert(0, str(ROOT))
    from app import key_config
    c = key_config._coerce({
        "bridge_auto_connect": True,
        "lie_detect_enabled": True,
        "lie_detect_loose": True,
        "lie_detect_interval_ms": 250,
        "lie_detect_action": "pause",
        "lie_detect_wechat": False,
        "lie_detect_beep": False,
    })
    assert c["bridge_auto_connect"] is True
    assert c["lie_detect_enabled"] is True
    assert c["lie_detect_loose"] is True
    assert c["lie_detect_interval_ms"] == 250
    assert c["lie_detect_action"] == "pause"
    assert c["lie_detect_wechat"] is False
    assert c["lie_detect_beep"] is False
    c_def = key_config._coerce(None)
    assert c_def["bridge_auto_connect"] is False
    assert c_def["lie_detect_action"] == "stop"
    assert c_def["lie_detect_interval_ms"] == 500

    ui_src = (ROOT / "app" / "main_window_ui.py").read_text(encoding="utf-8")
    assert 'addTab(tab_lie, "测谎页面")' in ui_src
    assert "lay_lie.addWidget(g_lie)" in ui_src
    assert "lay_lie.addWidget(g_ugp1)" in ui_src
    assert "lay_lie.addWidget(g_notify)" in ui_src
    assert "lay_auto.addWidget(g_ugp1)" not in ui_src
    assert "lay_auto.addWidget(g_notify)" not in ui_src
    assert "ugp1_auto_connect_check" in ui_src

    script_src = (ROOT / "app" / "main_window_script.py").read_text(encoding="utf-8")
    assert "def _bridge_enabled(self)" in script_src
    assert "def _handle_lie_confirmed(self" in script_src
    assert "self._stop_script()" in script_src
    assert "self.script_runner.set_paused(True)" in script_src

    runner_src = (ROOT / "app" / "script_runner.py").read_text(encoding="utf-8")
    assert "def set_paused(self, paused: bool)" in runner_src

    lie_src = (ROOT / "app" / "lie_detector.py").read_text(encoding="utf-8")
    assert "class DialogValidator:" in lie_src
    assert "class LieDetectWorker(QObject):" in lie_src

    print("[PASS] Lie detection tab & bridge auto-connect toggle verification passed.")


def main() -> None:
    print(f"[ROOT] {ROOT}")
    changed = apply_all()
    print(f"DONE: 8 files patched & compiled ({changed} updated).")
    if "--verify" in sys.argv:
        run_verify()


if __name__ == "__main__":
    main()
