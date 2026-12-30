#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Batch 3 补丁：UI 精简清理 + 桥接断线 2 分钟企业微信通知 + 高频配置集中到主界面。

包含：
1. 删除「屏幕与识别」→「3 · 检测统计」表格（保留底部一行 summary_label 摘要）。
2. 彻底删除「画布视图」→「休息区」模块及相关 UI/配置/脚本主循环调用。
3. 彻底删除「自动化」→「断线自动重连（登录页/账号/密码）」及相关 UI/配置/脚本主循环调用。
4. 修复脚本桥接断线通知：已连接后退回 listening 或 disconnected 持续 2 分钟未恢复发企业微信通知，恢复后补发。
5. 「画布视图」增加 FULLMAP_SCROLL_CAPTURE（采集卷轴拼接素材）勾选框、驻留模式与顺路漫游概率。
6. 「自动化」增加企业微信 Webhook 链接配置（读写 wechat_webhook.txt）+ 测试按钮，以及测谎录像开关与保存目录。
7. 「按键」增加血蓝条识别模式（像素色条/EasyOCR）、拟人化总开关与节奏层勾选、告警开关与阈值（停手/离区/卷轴）。
"""

from __future__ import annotations

import json
import os
import py_compile
import subprocess
import sys
import tempfile
import types
from pathlib import Path


def _detect_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here, here.parent, Path.cwd()):
        if ((cand / "app" / "key_config.py").is_file()
                and (cand / "examples" / "demo_follow_me_main.py").is_file()):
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
    # 1. app/main_window_shared.py: 桥接断线防抖改为 2 分钟 + 导出 webhook 辅助
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_shared.py", [
        (
            "from .notify import WeChatNotifier",
            "from .notify import WEBHOOK_NAME, WeChatNotifier, resolve_webhook",
        ),
        (
            "UGP1_DOWN_DEBOUNCE_MS = 3000",
            "UGP1_DOWN_DEBOUNCE_MS = 120000",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 2. app/key_config.py: 新增界面配置字段 + 清理 rest_* / reconnect_*
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/key_config.py", [
        (
            "    \"allow_local_fallback\": False,     # B1: serial 后端下默认禁止串口故障回退本机 SendInput\n"
            "    \"reconnect_enabled\": False,\n"
            "    \"reconnect_login_mode\": \"auto\",    # auto / official / classic\n"
            "    \"reconnect_account\": \"\",\n"
            "    \"reconnect_password_dpapi\": \"\",   # 只保存 dpapi1:Base64，禁止明文\n"
            "    \"reconnect_template_dir\": \"\",\n"
            "    \"reconnect_match_threshold\": 0.78,",
            "    \"allow_local_fallback\": False,     # B1: serial 后端下默认禁止串口故障回退本机 SendInput",
        ),
        (
            "    # 休息点：开启后按 挂机时长/休息时长 循环；坐标允许在平台容错圈外\n"
            "    \"rest_enabled\": False,\n"
            "    \"rest_point\": {\"x\": None, \"y\": None,\n"
            "                   \"zone_w\": 0, \"zone_h\": 0,\n"
            "                   \"nx\": None, \"ny\": None},\n"
            "    \"rest_grind_s\": 300,               # 本次挂机基准时长（秒，脚本按 ±15% 随机）\n"
            "    \"rest_rest_s\": 60,                 # 本次休息基准时长（秒，脚本按 ±15% 随机）\n"
            "    \"rest_radius_px\": 6.0,             # 休息点范围半径（小地图像素），可界面调整\n"
            "    \"rest_jump_start_px\": 40.0,        # 水平距离小于它才进入持续跳跃靠近\n",
            "",
        ),
        (
            "    \"fullmap_enable_long_drop\": True,              # 全图巡路动作开关：允许长落/大跳落",
            "    \"fullmap_enable_long_drop\": True,              # 全图巡路动作开关：允许长落/大跳落\n"
            "    \"fullmap_scroll_capture\": False,              # 画布视图：采集卷轴拼接素材（落盘截图）\n"
            "    # ---- 告警与测谎录像（界面可配，脚本启动读取）----\n"
            "    \"attack_stall_warn_s\": 60.0,                  # 长时间未攻击看门狗提醒阈值（秒）\n"
            "    \"away_alert_enabled\": True,                   # 离区提醒总开关\n"
            "    \"away_alert_after_s\": 300.0,                  # 离开挂机区域超过该时长提醒（秒）\n"
            "    \"jz_alert_enabled\": True,                     # 卷轴出现企业微信提醒开关\n"
            "    \"jc_rec_enabled\": True,                       # 测谎小游戏自动录像开关\n"
            "    \"jc_rec_dir\": r\"E:\\w11\\自动\\测谎截图\",      # 测谎录像保存目录",
        ),
        (
            "        \"reconnect_enabled\": bool(DEFAULT_KEY_CONFIG[\"reconnect_enabled\"]),\n"
            "        \"reconnect_login_mode\": str(DEFAULT_KEY_CONFIG[\"reconnect_login_mode\"]),\n"
            "        \"reconnect_account\": str(DEFAULT_KEY_CONFIG[\"reconnect_account\"]),\n"
            "        \"reconnect_password_dpapi\": str(DEFAULT_KEY_CONFIG[\"reconnect_password_dpapi\"]),\n"
            "        \"reconnect_template_dir\": str(DEFAULT_KEY_CONFIG[\"reconnect_template_dir\"]),\n"
            "        \"reconnect_match_threshold\": float(DEFAULT_KEY_CONFIG[\"reconnect_match_threshold\"]),\n",
            "",
        ),
        (
            "        \"rest_enabled\": bool(DEFAULT_KEY_CONFIG[\"rest_enabled\"]),\n"
            "        \"rest_point\": dict(DEFAULT_KEY_CONFIG[\"rest_point\"]),\n"
            "        \"rest_grind_s\": int(DEFAULT_KEY_CONFIG[\"rest_grind_s\"]),\n"
            "        \"rest_rest_s\": int(DEFAULT_KEY_CONFIG[\"rest_rest_s\"]),\n"
            "        \"rest_radius_px\": float(DEFAULT_KEY_CONFIG[\"rest_radius_px\"]),\n"
            "        \"rest_jump_start_px\": float(DEFAULT_KEY_CONFIG[\"rest_jump_start_px\"]),\n",
            "",
        ),
        (
            "        \"ui_verbose_log\": bool(DEFAULT_KEY_CONFIG[\"ui_verbose_log\"]),\n"
            "        \"combat_fence\": None,",
            "        \"ui_verbose_log\": bool(DEFAULT_KEY_CONFIG[\"ui_verbose_log\"]),\n"
            "        \"fullmap_scroll_capture\": bool(DEFAULT_KEY_CONFIG[\"fullmap_scroll_capture\"]),\n"
            "        \"attack_stall_warn_s\": float(DEFAULT_KEY_CONFIG[\"attack_stall_warn_s\"]),\n"
            "        \"away_alert_enabled\": bool(DEFAULT_KEY_CONFIG[\"away_alert_enabled\"]),\n"
            "        \"away_alert_after_s\": float(DEFAULT_KEY_CONFIG[\"away_alert_after_s\"]),\n"
            "        \"jz_alert_enabled\": bool(DEFAULT_KEY_CONFIG[\"jz_alert_enabled\"]),\n"
            "        \"jc_rec_enabled\": bool(DEFAULT_KEY_CONFIG[\"jc_rec_enabled\"]),\n"
            "        \"jc_rec_dir\": str(DEFAULT_KEY_CONFIG[\"jc_rec_dir\"]),\n"
            "        \"combat_fence\": None,",
        ),
        (
            "    reconnect_on = data.get(\"reconnect_enabled\", out[\"reconnect_enabled\"])\n"
            "    if isinstance(reconnect_on, str):\n"
            "        reconnect_on = reconnect_on.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "    out[\"reconnect_enabled\"] = bool(reconnect_on)\n"
            "    login_mode = str(data.get(\"reconnect_login_mode\") or \"auto\").strip().lower()\n"
            "    if login_mode in (\"auto\", \"official\", \"classic\"):\n"
            "        out[\"reconnect_login_mode\"] = login_mode\n"
            "    out[\"reconnect_account\"] = str(data.get(\"reconnect_account\") or \"\").strip()[:256]\n"
            "    # 历史/外部配置若写了明文，拒绝透传；只能由界面重新输入后转成 DPAPI。\n"
            "    password_token = str(data.get(\"reconnect_password_dpapi\") or \"\").strip()\n"
            "    out[\"reconnect_password_dpapi\"] = (password_token[:8192]\n"
            "                                               if password_token.startswith(\"dpapi1:\") else \"\")\n"
            "    out[\"reconnect_template_dir\"] = str(\n"
            "        data.get(\"reconnect_template_dir\") or \"\").strip()[:1024]\n"
            "    try:\n"
            "        out[\"reconnect_match_threshold\"] = max(\n"
            "            0.30, min(0.99, float(data.get(\"reconnect_match_threshold\",\n"
            "                                           out[\"reconnect_match_threshold\"]))))\n"
            "    except (TypeError, ValueError):\n"
            "        pass\n",
            "",
        ),
        (
            "    rest_enabled = data.get(\"rest_enabled\", out[\"rest_enabled\"])\n"
            "    if isinstance(rest_enabled, str):\n"
            "        rest_enabled = rest_enabled.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "    out[\"rest_enabled\"] = bool(rest_enabled)\n"
            "    rest_point = data.get(\"rest_point\")\n"
            "    if isinstance(rest_point, dict):\n"
            "        def _rnum(key):\n"
            "            try:\n"
            "                val = rest_point.get(key)\n"
            "                return None if val is None else float(val)\n"
            "            except (TypeError, ValueError):\n"
            "                return None\n"
            "        rpx, rpy = _rnum(\"x\"), _rnum(\"y\")\n"
            "        rnx, rny = _rnum(\"nx\"), _rnum(\"ny\")\n"
            "        try:\n"
            "            rzw = max(0, int(rest_point.get(\"zone_w\") or 0))\n"
            "            rzh = max(0, int(rest_point.get(\"zone_h\") or 0))\n"
            "        except (TypeError, ValueError):\n"
            "            rzw = rzh = 0\n"
            "        out[\"rest_point\"] = {\"x\": rpx, \"y\": rpy, \"nx\": rnx, \"ny\": rny,\n"
            "                             \"zone_w\": rzw, \"zone_h\": rzh}\n"
            "    for field in (\"rest_grind_s\", \"rest_rest_s\"):\n"
            "        try:\n"
            "            out[field] = max(1, min(86400, int(data.get(field, out[field]))))\n"
            "        except (TypeError, ValueError):\n"
            "            pass\n"
            "    try:\n"
            "        out[\"rest_radius_px\"] = max(\n"
            "            0.5, min(50.0, float(data.get(\"rest_radius_px\",\n"
            "                                          out[\"rest_radius_px\"]))))\n"
            "    except (TypeError, ValueError):\n"
            "        pass\n",
            "",
        ),
        (
            "    try:\n"
            "        out[\"rest_jump_start_px\"] = max(\n"
            "            0.0, min(1000.0, float(data.get(\"rest_jump_start_px\",\n"
            "                                            out[\"rest_jump_start_px\"]))))\n"
            "    except (TypeError, ValueError):\n"
            "        pass\n",
            "",
        ),
        (
            "    for _ef in (\"allow_local_fallback\",\n"
            "                \"hud_mask_enabled\",\n"
            "                \"fullmap_enable_jump_grab\", \"fullmap_enable_rope_jump\",\n"
            "                \"fullmap_enable_long_drop\"):\n"
            "        _ev = data.get(_ef, DEFAULT_KEY_CONFIG[_ef])\n"
            "        if isinstance(_ev, str):\n"
            "            _ev = _ev.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "        out[_ef] = bool(_ev)",
            "    for _ef in (\"allow_local_fallback\",\n"
            "                \"hud_mask_enabled\",\n"
            "                \"fullmap_enable_jump_grab\", \"fullmap_enable_rope_jump\",\n"
            "                \"fullmap_enable_long_drop\", \"fullmap_scroll_capture\",\n"
            "                \"away_alert_enabled\", \"jz_alert_enabled\", \"jc_rec_enabled\"):\n"
            "        _ev = data.get(_ef, DEFAULT_KEY_CONFIG[_ef])\n"
            "        if isinstance(_ev, str):\n"
            "            _ev = _ev.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "        out[_ef] = bool(_ev)\n"
            "    out[\"attack_stall_warn_s\"] = _finite_float(\n"
            "        data.get(\"attack_stall_warn_s\", out[\"attack_stall_warn_s\"]),\n"
            "        out[\"attack_stall_warn_s\"], 5.0, 3600.0)\n"
            "    out[\"away_alert_after_s\"] = _finite_float(\n"
            "        data.get(\"away_alert_after_s\", out[\"away_alert_after_s\"]),\n"
            "        out[\"away_alert_after_s\"], 5.0, 86400.0)\n"
            "    _rec_dir = str(data.get(\"jc_rec_dir\") or \"\").strip()[:512]\n"
            "    if _rec_dir:\n"
            "        out[\"jc_rec_dir\"] = _rec_dir",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 3. app/main_window.py: 移除 rest_point + KEY_ATTACK_CFG_FIELDS 加 vital_mode
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window.py", [
        (
            "        self.platform_center = dict(self.key_config.get(\"platform_center\") or {})\n"
            "        self.rest_point = dict(self.key_config.get(\"rest_point\") or {})",
            "        self.platform_center = dict(self.key_config.get(\"platform_center\") or {})",
        ),
        (
            "        self._refresh_platform_marker()\n"
            "        self._refresh_rest_marker()",
            "        self._refresh_platform_marker()",
        ),
        (
            "        \"potion_enabled\",\n"
            "        \"heal_key\", \"mana_key\", \"hp_potion_pct\", \"mp_potion_pct\",",
            "        \"potion_enabled\", \"vital_mode\",\n"
            "        \"heal_key\", \"mana_key\", \"hp_potion_pct\", \"mp_potion_pct\",",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 4. app/main_window_ui.py: 删检测统计/休息区/重连 + 加所有新 GUI 控件
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_ui.py", [
        (
            "        g_canvas_rope = QGroupBox(\"绳子 / 安全区 / 瞬移点 / 下跳点\")\n"
            "        v_canvas_rope = QVBoxLayout(g_canvas_rope)\n"
            "        lay_canvas.addWidget(g_canvas_rope)\n"
            "        g_canvas_rest = QGroupBox(\"休息区\")\n"
            "        v_canvas_rest = QVBoxLayout(g_canvas_rest)\n"
            "        lay_canvas.addWidget(g_canvas_rest)",
            "        g_canvas_rope = QGroupBox(\"绳子 / 安全区 / 瞬移点 / 下跳点\")\n"
            "        v_canvas_rope = QVBoxLayout(g_canvas_rope)\n"
            "        lay_canvas.addWidget(g_canvas_rope)",
        ),
        (
            "        # ---------------- 统计 ----------------\n"
            "        g_stats = QGroupBox(\"3 · 检测统计\")\n"
            "        v = QVBoxLayout(g_stats)\n"
            "        self.stats_table = QTableWidget(0, 3)\n"
            "        self.stats_table.setHorizontalHeaderLabels([\"类别\", \"数量\", \"最高置信度\"])\n"
            "        self.stats_table.verticalHeader().setVisible(False)\n"
            "        self.stats_table.setEditTriggers(QTableWidget.NoEditTriggers)\n"
            "        self.stats_table.setSelectionMode(QTableWidget.NoSelection)\n"
            "        self.stats_table.horizontalHeader().setStretchLastSection(True)\n"
            "        self.stats_table.setMinimumHeight(130)\n"
            "        v.addWidget(self.stats_table)\n"
            "\n"
            "        lay_screen.addWidget(g_stats)\n",
            "",
        ),
        (
            "        self.potion_enabled_check.toggled.connect(self._on_potion_enabled_toggled)\n"
            "        key_form.addRow(\"\", self.potion_enabled_check)",
            "        self.potion_enabled_check.toggled.connect(self._on_potion_enabled_toggled)\n"
            "        key_form.addRow(\"\", self.potion_enabled_check)\n"
            "\n"
            "        self.vital_mode_combo = QComboBox()\n"
            "        self.vital_mode_combo.addItem(\"像素色条（极速，推荐）\", \"color\")\n"
            "        self.vital_mode_combo.addItem(\"EasyOCR（数字识别）\", \"ocr\")\n"
            "        _vmode_idx = self.vital_mode_combo.findData(\n"
            "            str(self.key_config.get(\"vital_mode\") or \"color\").strip().lower())\n"
            "        self.vital_mode_combo.setCurrentIndex(_vmode_idx if _vmode_idx >= 0 else 0)\n"
            "        self.vital_mode_combo.setToolTip(\n"
            "            \"像素色条：直接测量血条/蓝条颜色填充比例，耗时 <0.2ms；\\n\"\n"
            "            \"EasyOCR：识别血蓝条数字（已加画面变化门控与单行快路径）。\")\n"
            "        self.vital_mode_combo.currentIndexChanged.connect(self._on_vital_mode_changed)\n"
            "        self._wheel_safe(self.vital_mode_combo)\n"
            "        key_form.addRow(\"血蓝识别\", self.vital_mode_combo)",
        ),
        (
            "        edge_row.addWidget(self.fullmap_long_drop_check)\n"
            "        edge_row.addStretch(1)\n"
            "        canvas_form.addRow(\"巡路动作\", edge_row)",
            "        edge_row.addWidget(self.fullmap_long_drop_check)\n"
            "        edge_row.addStretch(1)\n"
            "        canvas_form.addRow(\"巡路动作\", edge_row)\n"
            "\n"
            "        # 全图巡路行为微调（驻留模式 + 顺路漫游概率）与卷轴素材采集开关\n"
            "        roam_row = QHBoxLayout()\n"
            "        roam_row.setContentsMargins(0, 0, 0, 0)\n"
            "        roam_row.setSpacing(6)\n"
            "        self.fullmap_dwell_mode_combo = QComboBox()\n"
            "        self.fullmap_dwell_mode_combo.addItem(\"偏置+前瞻(拟人)\", \"arrival_bias\")\n"
            "        self.fullmap_dwell_mode_combo.addItem(\"平台中心\", \"center\")\n"
            "        _dm_idx = self.fullmap_dwell_mode_combo.findData(\n"
            "            str(self.key_config.get(\"fullmap_dwell_point_mode\") or \"arrival_bias\"))\n"
            "        self.fullmap_dwell_mode_combo.setCurrentIndex(_dm_idx if _dm_idx >= 0 else 0)\n"
            "        self.fullmap_dwell_mode_combo.setToolTip(\n"
            "            \"全图巡路到达平台后的停点策略：\\n\"\n"
            "            \"偏置+前瞻：按朝向随机偏移并朝下一动作提前站位；\\n\"\n"
            "            \"平台中心：固定停在平台几何中心。\")\n"
            "        self.fullmap_dwell_mode_combo.currentIndexChanged.connect(self._save_key_config_now)\n"
            "        self.fullmap_roam_prob_spin = QSpinBox()\n"
            "        self.fullmap_roam_prob_spin.setRange(0, 100)\n"
            "        self.fullmap_roam_prob_spin.setSingleStep(5)\n"
            "        self.fullmap_roam_prob_spin.setSuffix(\" %\")\n"
            "        self.fullmap_roam_prob_spin.setFixedWidth(68)\n"
            "        self.fullmap_roam_prob_spin.setValue(\n"
            "            int(round(float(self.key_config.get(\"fullmap_roam_prob\", 0.75)) * 100)))\n"
            "        self.fullmap_roam_prob_spin.setToolTip(\"顺路往平台较宽一侧多走半段的概率（0~100%）\")\n"
            "        self.fullmap_roam_prob_spin.valueChanged.connect(self._save_key_config_now)\n"
            "        self._wheel_safe(self.fullmap_dwell_mode_combo, self.fullmap_roam_prob_spin)\n"
            "        roam_row.addWidget(self.fullmap_dwell_mode_combo, 1)\n"
            "        roam_row.addWidget(QLabel(\"漫游\"))\n"
            "        roam_row.addWidget(self.fullmap_roam_prob_spin)\n"
            "        canvas_form.addRow(\"巡路行为\", roam_row)\n"
            "\n"
            "        self.fullmap_scroll_capture_check = QCheckBox(\"采集卷轴拼接素材（落盘截图）\")\n"
            "        self.fullmap_scroll_capture_check.setChecked(\n"
            "            bool(self.key_config.get(\"fullmap_scroll_capture\", False)))\n"
            "        self.fullmap_scroll_capture_check.setToolTip(\n"
            "            \"勾选后（全图巡路时）以 ~10fps 将小地图画布逐帧保存到 outputs/fullmap_scroll_seq/；\\n\"\n"
            "            \"日常挂机请保持取消，避免持续写盘。切换立即生效。\")\n"
            "        self.fullmap_scroll_capture_check.toggled.connect(self._save_key_config_now)\n"
            "        canvas_form.addRow(\"卷轴采集\", self.fullmap_scroll_capture_check)",
        ),
        (
            "        # 休息点：挂机时长到 → 走到休息点 X → 按一次跳跃 → 休息倒计时 → 回到挂机；\n"
            "        # 关闭即完全恢复原纯挂机，不影响原有巡逻 / 攻击逻辑。\n"
            "        rest_row = QHBoxLayout()\n"
            "        self.rest_enabled_check = QCheckBox(\"启用休息点\")\n"
            "        self.rest_enabled_check.setChecked(\n"
            "            bool(self.key_config.get(\"rest_enabled\", False)))\n"
            "        self.rest_enabled_check.setToolTip(\n"
            "            \"开启后：挂机时长到了先普通走位接近，进入「跳跃起点」距离后持续跳跃\"\n"
            "            \"到休息点范围内，休息一段时间后返回，如此循环。\\n\"\n"
            "            \"关闭 = 完全恢复原来的纯挂机。\")\n"
            "        self.rest_enabled_check.toggled.connect(self._on_rest_enabled_toggled)\n"
            "        self.btn_zoom_pick_rest = QPushButton(\"放大选休息点…\")\n"
            "        self.btn_zoom_pick_rest.setToolTip(\n"
            "            \"把小地图区域放大后点一下设定休息点；允许选在平台容错圈之外。\\n\"\n"
            "            \"坐标保存到 key_config.json，供脚本前往/返回。\")\n"
            "        self.btn_zoom_pick_rest.clicked.connect(\n"
            "            lambda: self._open_zoom_picker(\"rest\"))\n"
            "        rest_row.addWidget(self.rest_enabled_check)\n"
            "        rest_row.addWidget(self.btn_zoom_pick_rest)\n"
            "        v_canvas_rest.addLayout(rest_row)\n"
            "\n"
            "        rest_time_row = QHBoxLayout()\n"
            "        self.rest_grind_spin = QSpinBox()\n"
            "        self.rest_grind_spin.setRange(1, 86400)\n"
            "        self.rest_grind_spin.setSuffix(\" s\")\n"
            "        self.rest_grind_spin.setValue(\n"
            "            int(self.key_config.get(\"rest_grind_s\", 300)))\n"
            "        self.rest_grind_spin.setToolTip(\n"
            "            \"每次挂机多久去休息一次（基准值，脚本每次按 ±15% 随机）。\")\n"
            "        self.rest_grind_spin.valueChanged.connect(self._save_key_config_now)\n"
            "        self.rest_rest_spin = QSpinBox()\n"
            "        self.rest_rest_spin.setRange(1, 86400)\n"
            "        self.rest_rest_spin.setSuffix(\" s\")\n"
            "        self.rest_rest_spin.setValue(\n"
            "            int(self.key_config.get(\"rest_rest_s\", 60)))\n"
            "        self.rest_rest_spin.setToolTip(\n"
            "            \"每次休息多久（基准值，脚本每次按 ±15% 随机）。\")\n"
            "        self.rest_rest_spin.valueChanged.connect(self._save_key_config_now)\n"
            "        self._wheel_safe(self.rest_grind_spin, self.rest_rest_spin)\n"
            "        rest_time_row.addWidget(QLabel(\"挂机时长\"))\n"
            "        rest_time_row.addWidget(self.rest_grind_spin, 1)\n"
            "        rest_time_row.addWidget(QLabel(\"休息时长\"))\n"
            "        rest_time_row.addWidget(self.rest_rest_spin, 1)\n"
            "        v_canvas_rest.addLayout(rest_time_row)\n"
            "\n"
            "        rest_area_row = QHBoxLayout()\n"
            "        self.rest_radius_spin = QDoubleSpinBox()\n"
            "        self.rest_radius_spin.setRange(0.5, 50.0)\n"
            "        self.rest_radius_spin.setSingleStep(0.5)\n"
            "        self.rest_radius_spin.setDecimals(1)\n"
            "        self.rest_radius_spin.setSuffix(\" px\")\n"
            "        self.rest_radius_spin.setValue(\n"
            "            float(self.key_config.get(\"rest_radius_px\", 6.0)))\n"
            "        self.rest_radius_spin.setToolTip(\n"
            "            \"休息点范围半径（小地图像素）：dx²+dy² 在圆内才算到达；\"\n"
            "            \"休息期间离开会自动走回。默认 6px。\")\n"
            "        self.rest_radius_spin.valueChanged.connect(self._save_key_config_now)\n"
            "        self._wheel_safe(self.rest_radius_spin)\n"
            "        rest_area_row.addWidget(QLabel(\"范围半径\"))\n"
            "        rest_area_row.addWidget(self.rest_radius_spin, 1)\n"
            "        self.rest_jump_spin = QDoubleSpinBox()\n"
            "        self.rest_jump_spin.setRange(0.0, 500.0)\n"
            "        self.rest_jump_spin.setSingleStep(5.0)\n"
            "        self.rest_jump_spin.setDecimals(0)\n"
            "        self.rest_jump_spin.setSuffix(\" px\")\n"
            "        self.rest_jump_spin.setValue(\n"
            "            float(self.key_config.get(\"rest_jump_start_px\", 40.0)))\n"
            "        self.rest_jump_spin.setToolTip(\n"
            "            \"水平距离小于它才进入「持续跳跃靠近」；之前只普通走位。默认 40px。\")\n"
            "        self.rest_jump_spin.valueChanged.connect(self._save_key_config_now)\n"
            "        self._wheel_safe(self.rest_jump_spin)\n"
            "        rest_area_row.addWidget(QLabel(\"跳跃起点\"))\n"
            "        rest_area_row.addWidget(self.rest_jump_spin, 1)\n"
            "        v_canvas_rest.addLayout(rest_area_row)\n"
            "\n"
            "        self.rest_label = QLabel(\"休息点：未设置\")\n"
            "        self.rest_label.setObjectName(\"Hint\")\n"
            "        self.rest_label.setWordWrap(True)\n"
            "        v_canvas_rest.addWidget(self.rest_label)\n",
            "",
        ),
        (
            "        lay_keys.addWidget(g_keys)",
            "        lay_keys.addWidget(g_keys)\n"
            "\n"
            "        # ---------------- 拟人化与告警 ----------------\n"
            "        g_human = QGroupBox(\"拟人化与告警阈值（脚本启动生效）\")\n"
            "        v_hum = QVBoxLayout(g_human)\n"
            "        self.human_enabled_check = QCheckBox(\"启用拟人化总开关\")\n"
            "        self.human_enabled_check.setChecked(\n"
            "            bool(self.key_config.get(\"human_enabled\", True)))\n"
            "        self.human_enabled_check.toggled.connect(self._save_key_config_now)\n"
            "        v_hum.addWidget(self.human_enabled_check)\n"
            "\n"
            "        rhy_row1 = QHBoxLayout()\n"
            "        self.human_rhythm_check = QCheckBox(\"节奏慢漂移\")\n"
            "        self.human_rhythm_check.setChecked(\n"
            "            bool(self.key_config.get(\"human_rhythm_enabled\", True)))\n"
            "        self.human_rhythm_check.setToolTip(\"1/f 慢漂移，让操作节奏随时间自然起伏\")\n"
            "        self.human_rhythm_check.toggled.connect(self._save_key_config_now)\n"
            "        self.human_exgauss_check = QCheckBox(\"ex-Gaussian 反应\")\n"
            "        self.human_exgauss_check.setChecked(\n"
            "            bool(self.key_config.get(\"human_exgauss_enabled\", True)))\n"
            "        self.human_exgauss_check.setToolTip(\"高斯主体 + 指数尾，更贴合真人反应时间分布\")\n"
            "        self.human_exgauss_check.toggled.connect(self._save_key_config_now)\n"
            "        rhy_row1.addWidget(self.human_rhythm_check)\n"
            "        rhy_row1.addWidget(self.human_exgauss_check)\n"
            "        rhy_row1.addStretch(1)\n"
            "        v_hum.addLayout(rhy_row1)\n"
            "\n"
            "        rhy_row2 = QHBoxLayout()\n"
            "        self.human_hick_check = QCheckBox(\"Hick 律犹豫\")\n"
            "        self.human_hick_check.setChecked(\n"
            "            bool(self.key_config.get(\"human_hick_enabled\", True)))\n"
            "        self.human_hick_check.setToolTip(\"怪物越多，切换目标的微停顿按对数略增\")\n"
            "        self.human_hick_check.toggled.connect(self._save_key_config_now)\n"
            "        self.human_burst_check = QCheckBox(\"爆发-停顿（降效）\")\n"
            "        self.human_burst_check.setChecked(\n"
            "            bool(self.key_config.get(\"human_burst_enabled\", False)))\n"
            "        self.human_burst_check.setToolTip(\"连续操作后随机长停顿 0.5~3s，会降低刷图效率，默认关\")\n"
            "        self.human_burst_check.toggled.connect(self._save_key_config_now)\n"
            "        rhy_row2.addWidget(self.human_hick_check)\n"
            "        rhy_row2.addWidget(self.human_burst_check)\n"
            "        rhy_row2.addStretch(1)\n"
            "        v_hum.addLayout(rhy_row2)\n"
            "\n"
            "        alert_form = QFormLayout()\n"
            "        self.attack_stall_spin = QSpinBox()\n"
            "        self.attack_stall_spin.setRange(5, 3600)\n"
            "        self.attack_stall_spin.setSingleStep(10)\n"
            "        self.attack_stall_spin.setSuffix(\" s\")\n"
            "        self.attack_stall_spin.setValue(\n"
            "            int(round(float(self.key_config.get(\"attack_stall_warn_s\", 60.0)))))\n"
            "        self.attack_stall_spin.setToolTip(\"连续这么久未攻击时通过企业微信告警\")\n"
            "        self.attack_stall_spin.valueChanged.connect(self._save_key_config_now)\n"
            "        alert_form.addRow(\"停手看门狗\", self.attack_stall_spin)\n"
            "\n"
            "        away_row = QHBoxLayout()\n"
            "        self.away_alert_check = QCheckBox(\"启用离区提醒\")\n"
            "        self.away_alert_check.setChecked(\n"
            "            bool(self.key_config.get(\"away_alert_enabled\", True)))\n"
            "        self.away_alert_check.toggled.connect(self._save_key_config_now)\n"
            "        self.away_alert_spin = QSpinBox()\n"
            "        self.away_alert_spin.setRange(5, 86400)\n"
            "        self.away_alert_spin.setSingleStep(30)\n"
            "        self.away_alert_spin.setSuffix(\" s\")\n"
            "        self.away_alert_spin.setValue(\n"
            "            int(round(float(self.key_config.get(\"away_alert_after_s\", 300.0)))))\n"
            "        self.away_alert_spin.setToolTip(\"离开挂机区域超过该秒数发企业微信提醒\")\n"
            "        self.away_alert_spin.valueChanged.connect(self._save_key_config_now)\n"
            "        away_row.addWidget(self.away_alert_check)\n"
            "        away_row.addWidget(self.away_alert_spin)\n"
            "        away_row.addStretch(1)\n"
            "        alert_form.addRow(\"离区提醒\", away_row)\n"
            "\n"
            "        self.jz_alert_check = QCheckBox(\"启用卷轴出现企业微信提醒（jz*）\")\n"
            "        self.jz_alert_check.setChecked(\n"
            "            bool(self.key_config.get(\"jz_alert_enabled\", True)))\n"
            "        self.jz_alert_check.toggled.connect(self._save_key_config_now)\n"
            "        alert_form.addRow(\"\", self.jz_alert_check)\n"
            "        self._wheel_safe(self.attack_stall_spin, self.away_alert_spin)\n"
            "        v_hum.addLayout(alert_form)\n"
            "        lay_keys.addWidget(g_human)",
        ),
        (
            "        self.reconnect_check = QCheckBox(\"断线后自动重连（仅挂机脚本运行时）\")\n"
            "        self.reconnect_check.setChecked(bool(self.key_config.get(\"reconnect_enabled\", False)))\n"
            "        self.reconnect_check.setToolTip(\n"
            "            \"参考图连续两个新鲜帧确认后才接管；先释放全部按键并停止战斗，\"\n"
            "            \"地图就绪两帧后恢复。F12/停止始终优先。参考图目录可在 key_config.json 配置。\")\n"
            "        self.reconnect_check.toggled.connect(self._save_key_config_now)\n"
            "        v.addWidget(self.reconnect_check)\n"
            "        reconnect_form = QFormLayout()\n"
            "        self.reconnect_mode_combo = QComboBox()\n"
            "        self.reconnect_mode_combo.addItem(\"自动识别官方/经典登录页\", \"auto\")\n"
            "        self.reconnect_mode_combo.addItem(\"官方登录页\", \"official\")\n"
            "        self.reconnect_mode_combo.addItem(\"经典登录页\", \"classic\")\n"
            "        idx = self.reconnect_mode_combo.findData(\n"
            "            str(self.key_config.get(\"reconnect_login_mode\", \"auto\")))\n"
            "        self.reconnect_mode_combo.setCurrentIndex(max(0, idx))\n"
            "        self.reconnect_mode_combo.currentIndexChanged.connect(self._save_key_config_now)\n"
            "        self._wheel_safe(self.reconnect_mode_combo)\n"
            "        reconnect_form.addRow(\"登录页\", self.reconnect_mode_combo)\n"
            "        self.reconnect_account_edit = QLineEdit(\n"
            "            str(self.key_config.get(\"reconnect_account\", \"\")))\n"
            "        self.reconnect_account_edit.setMaxLength(256)\n"
            "        self.reconnect_account_edit.editingFinished.connect(self._save_key_config_now)\n"
            "        reconnect_form.addRow(\"账号\", self.reconnect_account_edit)\n"
            "        self.reconnect_password_edit = QLineEdit()\n"
            "        self.reconnect_password_edit.setEchoMode(QLineEdit.Password)\n"
            "        self.reconnect_password_edit.setMaxLength(512)\n"
            "        self.reconnect_password_edit.setPlaceholderText(\n"
            "            \"已保存 DPAPI 密文；留空保持不变\"\n"
            "            if self.key_config.get(\"reconnect_password_dpapi\") else\n"
            "            \"输入后仅保存当前 Windows 用户的 DPAPI 密文\")\n"
            "        self.reconnect_password_edit.editingFinished.connect(self._save_key_config_now)\n"
            "        reconnect_form.addRow(\"密码\", self.reconnect_password_edit)\n"
            "        v.addLayout(reconnect_form)\n",
            "",
        ),
        (
            "        lay_auto.addWidget(g_ugp1)",
            "        lay_auto.addWidget(g_ugp1)\n"
            "\n"
            "        # ---------------- 企业微信通知与测谎录像 ----------------\n"
            "        g_notify = QGroupBox(\"8 · 企业微信通知与测谎录像\")\n"
            "        v_ntf = QVBoxLayout(g_notify)\n"
            "        ntf_form = QFormLayout()\n"
            "        wh_row = QHBoxLayout()\n"
            "        self.wechat_webhook_edit = QLineEdit(str(resolve_webhook().get(\"url\") or \"\"))\n"
            "        self.wechat_webhook_edit.setPlaceholderText(\"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...\")\n"
            "        self.wechat_webhook_edit.setToolTip(\"保存到程序目录 wechat_webhook.txt，主程序与挂机脚本共用\")\n"
            "        self.btn_webhook_save = QPushButton(\"保存\")\n"
            "        self.btn_webhook_save.clicked.connect(self._save_wechat_webhook)\n"
            "        self.btn_webhook_test = QPushButton(\"测试\")\n"
            "        self.btn_webhook_test.clicked.connect(self._test_wechat_webhook)\n"
            "        wh_row.addWidget(self.wechat_webhook_edit, 1)\n"
            "        wh_row.addWidget(self.btn_webhook_save)\n"
            "        wh_row.addWidget(self.btn_webhook_test)\n"
            "        ntf_form.addRow(\"企业微信链接\", wh_row)\n"
            "\n"
            "        self.jc_rec_enabled_check = QCheckBox(\"测谎小游戏自动录像（shapes 期间）\")\n"
            "        self.jc_rec_enabled_check.setChecked(\n"
            "            bool(self.key_config.get(\"jc_rec_enabled\", True)))\n"
            "        self.jc_rec_enabled_check.toggled.connect(self._save_key_config_now)\n"
            "        ntf_form.addRow(\"\", self.jc_rec_enabled_check)\n"
            "\n"
            "        rec_row = QHBoxLayout()\n"
            "        self.jc_rec_dir_edit = QLineEdit(\n"
            "            str(self.key_config.get(\"jc_rec_dir\") or r\"E:\\w11\\自动\\测谎截图\"))\n"
            "        self.jc_rec_dir_edit.editingFinished.connect(self._save_key_config_now)\n"
            "        self.btn_jc_rec_browse = QPushButton(\"浏览…\")\n"
            "        self.btn_jc_rec_browse.clicked.connect(self._browse_jc_rec_dir)\n"
            "        rec_row.addWidget(self.jc_rec_dir_edit, 1)\n"
            "        rec_row.addWidget(self.btn_jc_rec_browse)\n"
            "        ntf_form.addRow(\"录像保存目录\", rec_row)\n"
            "        v_ntf.addLayout(ntf_form)\n"
            "        lay_auto.addWidget(g_notify)",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 5. app/main_window_io.py: 删 stats_table 与休息区标签刷新
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_io.py", [
        (
            "    def _refresh_rest_label(self) -> None:\n"
            "        if not hasattr(self, \"rest_label\"):\n"
            "            return\n"
            "        point = self._rest_local_point()\n"
            "        if point is None:\n"
            "            self.rest_label.setText(\"休息点：未设置\")\n"
            "            return\n"
            "        self.rest_label.setText(\n"
            "            f\"休息点：({point[0]:.0f}, {point[1]:.0f})（小地图像素）\")\n"
            "\n"
            "    def _refresh_rest_marker(self) -> None:\n"
            "        \"\"\"刷新休息点文字；放大窗口正在选休息点时同时画十字（radius=0）。\"\"\"\n"
            "        self._refresh_rest_label()\n"
            "        dialog = self._zoom_dialog\n"
            "        if (dialog is not None\n"
            "                and getattr(self, \"_zoom_pick_target\", \"center\") == \"rest\"):\n"
            "            dialog.canvas.set_marker(self._rest_local_point(), 0.0)\n",
            "",
        ),
        (
            "    def _fill_stats(self, stats: list, total: int, speed: dict) -> None:\n"
            "        self.stats_table.setRowCount(len(stats))\n"
            "        for row, item in enumerate(stats):\n"
            "            color = class_color(item[\"cls_id\"])\n"
            "            name_item = QTableWidgetItem(item[\"name\"])\n"
            "            name_item.setForeground(color)\n"
            "            font = QFont()\n"
            "            font.setBold(True)\n"
            "            name_item.setFont(font)\n"
            "            self.stats_table.setItem(row, 0, name_item)\n"
            "            self.stats_table.setItem(row, 1, QTableWidgetItem(str(item[\"count\"])))\n"
            "            self.stats_table.setItem(row, 2, QTableWidgetItem(f\"{item['max_conf']:.3f}\"))\n"
            "        self.stats_table.resizeColumnsToContents()\n",
            "    def _fill_stats(self, stats: list, total: int, speed: dict) -> None:\n",
        ),
        (
            "    def _clear_stats(self) -> None:\n"
            "        self.stats_table.setRowCount(0)\n"
            "        self.display.clear_detections()",
            "    def _clear_stats(self) -> None:\n"
            "        self.display.clear_detections()",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 6. app/main_window_minimap.py: 移除休息区 + 卷轴采集改读界面勾选框
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_minimap.py", [
        (
            "    def _rest_local_point(self):\n"
            "        \"\"\"休息点换算成当前小地图区域的局部像素 (lx, ly)；未设置返回 None。\"\"\"\n"
            "        point = self.rest_point or {}\n"
            "        zone = self.zones.get(\"me\")\n"
            "        if not zone:\n"
            "            return None\n"
            "        zw, zh = int(zone[2]), int(zone[3])\n"
            "        nx, ny = point.get(\"nx\"), point.get(\"ny\")\n"
            "        if nx is not None and ny is not None:\n"
            "            return float(nx) * zw, float(ny) * zh\n"
            "        px, py = point.get(\"x\"), point.get(\"y\")\n"
            "        if px is None or py is None:\n"
            "            return None\n"
            "        sw = int(point.get(\"zone_w\") or zw) or zw\n"
            "        sh = int(point.get(\"zone_h\") or zh) or zh\n"
            "        return float(px) * zw / sw, float(py) * zh / sh\n",
            "",
        ),
        (
            "    def _set_rest_point_from_local(self, lx: float, ly: float,\n"
            "                                   zw: int, zh: int) -> None:\n"
            "        \"\"\"休息点统一入口：允许在平台容错圈外，只按小地图边界裁剪。\"\"\"\n"
            "        zw, zh = max(1, int(zw)), max(1, int(zh))\n"
            "        lx = min(max(float(lx), 0.0), max(0.0, zw - 1.0))\n"
            "        ly = min(max(float(ly), 0.0), max(0.0, zh - 1.0))\n"
            "        point = {\"x\": round(lx, 2), \"y\": round(ly, 2),\n"
            "                 \"nx\": round(lx / zw, 5), \"ny\": round(ly / zh, 5),\n"
            "                 \"zone_w\": zw, \"zone_h\": zh}\n"
            "        self.rest_point = point\n"
            "        self.key_config[\"rest_point\"] = point\n"
            "        self._save_key_config_now()\n"
            "        self._refresh_rest_marker()\n"
            "        self._publish_minimap()\n"
            "        self._log_script(\n"
            "            f\"[休息] 休息点已设为小地图局部 ({lx:.1f},{ly:.1f})\"\n"
            "            \"（允许在平台容错圈外）\")\n"
            "\n"
            "    def _on_rest_enabled_toggled(self, checked: bool) -> None:\n"
            "        self.key_config[\"rest_enabled\"] = bool(checked)\n"
            "        self._save_key_config_now()\n"
            "        self._publish_minimap()\n"
            "        self._log_script(f\"[休息] 休息点{'已启用' if checked else '已关闭'}\")\n",
            "",
        ),
        (
            "        if target not in (\"center\", \"rest\", \"rope\", \"safe\", \"tp\", \"drop\"):\n"
            "            target = \"center\"\n"
            "        self._zoom_pick_target = target\n"
            "        zone = self.zones.get(\"me\")\n"
            "        if not zone:\n"
            "            hint = (\"先画好小地图区域，再用放大选点\" if target in (\"center\", \"rest\")\n"
            "                    else \"先画好小地图区域，再用放大窗口画绳子/瞬移点/安全区\")",
            "        if target not in (\"center\", \"rope\", \"safe\", \"tp\", \"drop\"):\n"
            "            target = \"center\"\n"
            "        self._zoom_pick_target = target\n"
            "        zone = self.zones.get(\"me\")\n"
            "        if not zone:\n"
            "            hint = (\"先画好小地图区域，再用放大选点\" if target == \"center\"\n"
            "                    else \"先画好小地图区域，再用放大窗口画绳子/瞬移点/安全区\")",
        ),
        (
            "        if target == \"rest\":\n"
            "            self._zoom_dialog.hint.setText(\n"
            "                \"在小地图上点一下设定休息点（不含容错圈）\")\n"
            "        elif target == \"rope\":",
            "        if target == \"rope\":",
        ),
        (
            "    def _on_zoom_picked(self, lx: float, ly: float) -> None:\n"
            "        zone = self.zones.get(\"me\")\n"
            "        if not zone:\n"
            "            return\n"
            "        if getattr(self, \"_zoom_pick_target\", \"center\") == \"rest\":\n"
            "            self._set_rest_point_from_local(lx, ly,\n"
            "                                            int(zone[2]), int(zone[3]))\n"
            "            return\n"
            "        self._set_platform_center_from_local(lx, ly, int(zone[2]), int(zone[3]))",
            "    def _on_zoom_picked(self, lx: float, ly: float) -> None:\n"
            "        zone = self.zones.get(\"me\")\n"
            "        if not zone:\n"
            "            return\n"
            "        self._set_platform_center_from_local(lx, ly, int(zone[2]), int(zone[3]))",
        ),
        (
            "        if getattr(self, \"_zoom_pick_target\", \"center\") == \"rest\":\n"
            "            point = self._rest_local_point()\n"
            "            radius = 0.0\n"
            "        else:\n"
            "            point = self._platform_local_point()\n"
            "            radius = float(self.tolerance_spin.value())",
            "        point = self._platform_local_point()\n"
            "        radius = float(self.tolerance_spin.value())",
        ),
        (
            "            \"center\": dict(self.platform_center or {}),\n"
            "            \"rest_enabled\": (bool(self.rest_enabled_check.isChecked())\n"
            "                             if hasattr(self, \"rest_enabled_check\")\n"
            "                             else bool(self.key_config.get(\"rest_enabled\", False))),\n"
            "            \"rest_point\": dict(self.rest_point or {}),\n"
            "            \"rest_grind_s\": (int(self.rest_grind_spin.value())\n"
            "                             if hasattr(self, \"rest_grind_spin\")\n"
            "                             else int(self.key_config.get(\"rest_grind_s\", 300))),\n"
            "            \"rest_rest_s\": (int(self.rest_rest_spin.value())\n"
            "                            if hasattr(self, \"rest_rest_spin\")\n"
            "                            else int(self.key_config.get(\"rest_rest_s\", 60))),\n"
            "            \"rest_radius_px\": (\n"
            "                float(self.rest_radius_spin.value())\n"
            "                if hasattr(self, \"rest_radius_spin\")\n"
            "                else float(self.key_config.get(\"rest_radius_px\", 6.0))),\n"
            "            \"rest_jump_start_px\": (\n"
            "                float(self.rest_jump_spin.value())\n"
            "                if hasattr(self, \"rest_jump_spin\")\n"
            "                else float(self.key_config.get(\"rest_jump_start_px\", 40.0))),",
            "            \"center\": dict(self.platform_center or {}),",
        ),
        (
            "        if not FULLMAP_SCROLL_CAPTURE or frame is None or box is None:\n"
            "            return",
            "        cap_on = (bool(self.fullmap_scroll_capture_check.isChecked())\n"
            "                  if hasattr(self, \"fullmap_scroll_capture_check\")\n"
            "                  else bool(self.key_config.get(\"fullmap_scroll_capture\", FULLMAP_SCROLL_CAPTURE)))\n"
            "        if not cap_on or frame is None or box is None:\n"
            "            return",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 7. app/main_window_script.py: 删重连密码逻辑 + 加 Webhook/血蓝模式/录像目录槽函数
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_script.py", [
        (
            "    def _reconnect_password_token(self) -> str:\n"
            "        old = str(self.key_config.get(\"reconnect_password_dpapi\") or \"\")\n"
            "        edit = getattr(self, \"reconnect_password_edit\", None)\n"
            "        raw = edit.text() if edit is not None else \"\"\n"
            "        if not raw:\n"
            "            return old\n"
            "        try:\n"
            "            return protect_password(raw)\n"
            "        except OSError as exc:\n"
            "            self._log_script(f\"[重连] DPAPI 加密失败，保留旧密文：{exc}\")\n"
            "            return old",
            "    def _on_vital_mode_changed(self, _index: int = -1) -> None:\n"
            "        self._save_key_config_now()\n"
            "        self._vital_result = {\"hp\": None, \"mp\": None, \"ts\": 0.0}\n"
            "        self._vital_ocr_at = 0.0\n"
            "        self._refresh_vital_label()\n"
            "        mode = str(self.key_config.get(\"vital_mode\") or \"color\")\n"
            "        self._log_script(f\"[吃药] 血蓝条识别模式切换为：{mode}（立即生效）\")\n"
            "\n"
            "    def _save_wechat_webhook(self) -> None:\n"
            "        url = (self.wechat_webhook_edit.text().strip()\n"
            "               if hasattr(self, \"wechat_webhook_edit\") else \"\")\n"
            "        path = os.path.join(app_dir(), WEBHOOK_NAME)\n"
            "        try:\n"
            "            tmp = path + \".tmp\"\n"
            "            with open(tmp, \"w\", encoding=\"utf-8\") as fh:\n"
            "                fh.write((url + \"\\n\") if url else \"\")\n"
            "                fh.flush()\n"
            "                os.fsync(fh.fileno())\n"
            "            os.replace(tmp, path)\n"
            "            self._log_script(\n"
            "                f\"[通知] 企业微信 Webhook 已保存到 {path}\"\n"
            "                if url else f\"[通知] 企业微信 Webhook 已清空（{path}）\")\n"
            "        except OSError as exc:\n"
            "            self._log_script(f\"[通知] 保存企业微信 Webhook 失败：{exc}\")\n"
            "            QMessageBox.warning(self, \"保存失败\", str(exc))\n"
            "\n"
            "    def _test_wechat_webhook(self) -> None:\n"
            "        self._save_wechat_webhook()\n"
            "        url = (self.wechat_webhook_edit.text().strip()\n"
            "               if hasattr(self, \"wechat_webhook_edit\") else \"\")\n"
            "        if not url:\n"
            "            QMessageBox.information(self, \"测试通知\", \"请先填写企业微信 Webhook 链接。\")\n"
            "            return\n"
            "        self._notify_ugp1_async(\"【测试】sakalili 企业微信通知通道正常\", \"[通知测试]\")\n"
            "\n"
            "    def _browse_jc_rec_dir(self) -> None:\n"
            "        cur = (self.jc_rec_dir_edit.text().strip()\n"
            "               if hasattr(self, \"jc_rec_dir_edit\") else \"\") or app_dir()\n"
            "        picked = QFileDialog.getExistingDirectory(self, \"选择测谎录像保存目录\", cur)\n"
            "        if picked and hasattr(self, \"jc_rec_dir_edit\"):\n"
            "            self.jc_rec_dir_edit.setText(picked)\n"
            "            self._save_key_config_now()",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 8. app/main_window_capture.py: 配置收集/回填 + 桥接断开 2 分钟通知修复
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_capture.py", [
        (
            "            \"input_backend\": str(self.backend_combo.currentData() or \"serial\"),\n"
            "            \"reconnect_enabled\": (bool(self.reconnect_check.isChecked())\n"
            "                                  if hasattr(self, \"reconnect_check\")\n"
            "                                  else bool(self.key_config.get(\"reconnect_enabled\", False))),\n"
            "            \"reconnect_login_mode\": (str(self.reconnect_mode_combo.currentData() or \"auto\")\n"
            "                                     if hasattr(self, \"reconnect_mode_combo\")\n"
            "                                     else str(self.key_config.get(\"reconnect_login_mode\", \"auto\"))),\n"
            "            \"reconnect_account\": (self.reconnect_account_edit.text().strip()\n"
            "                                  if hasattr(self, \"reconnect_account_edit\")\n"
            "                                  else str(self.key_config.get(\"reconnect_account\", \"\"))),\n"
            "            \"reconnect_password_dpapi\": self._reconnect_password_token(),\n"
            "            \"reconnect_template_dir\": str(\n"
            "                self.key_config.get(\"reconnect_template_dir\") or \"\"),\n"
            "            \"reconnect_match_threshold\": float(\n"
            "                self.key_config.get(\"reconnect_match_threshold\", 0.78)),",
            "            \"input_backend\": str(self.backend_combo.currentData() or \"serial\"),",
        ),
        (
            "            \"platform_center\": dict(self.platform_center or {}),\n"
            "            \"rest_enabled\": (bool(self.rest_enabled_check.isChecked())\n"
            "                             if hasattr(self, \"rest_enabled_check\")\n"
            "                             else bool(self.key_config.get(\"rest_enabled\", False))),\n"
            "            \"rest_point\": dict(self.rest_point or {}),\n"
            "            \"rest_grind_s\": (int(self.rest_grind_spin.value())\n"
            "                             if hasattr(self, \"rest_grind_spin\")\n"
            "                             else int(self.key_config.get(\"rest_grind_s\", 300))),\n"
            "            \"rest_rest_s\": (int(self.rest_rest_spin.value())\n"
            "                            if hasattr(self, \"rest_rest_spin\")\n"
            "                            else int(self.key_config.get(\"rest_rest_s\", 60))),\n"
            "            \"rest_radius_px\": (\n"
            "                float(self.rest_radius_spin.value())\n"
            "                if hasattr(self, \"rest_radius_spin\")\n"
            "                else float(self.key_config.get(\"rest_radius_px\", 6.0))),\n"
            "            \"rest_jump_start_px\": (\n"
            "                float(self.rest_jump_spin.value())\n"
            "                if hasattr(self, \"rest_jump_spin\")\n"
            "                else float(self.key_config.get(\"rest_jump_start_px\", 40.0))),",
            "            \"platform_center\": dict(self.platform_center or {}),",
        ),
        (
            "            \"vital_mode\": str(self.key_config.get(\"vital_mode\") or \"color\"),\n"
            "            \"fullmap_enable_jump_grab\": (\n"
            "                bool(self.fullmap_jump_grab_check.isChecked())\n"
            "                if hasattr(self, \"fullmap_jump_grab_check\")\n"
            "                else bool(self.key_config.get(\"fullmap_enable_jump_grab\", True))),\n"
            "            \"fullmap_enable_rope_jump\": (\n"
            "                bool(self.fullmap_rope_jump_check.isChecked())\n"
            "                if hasattr(self, \"fullmap_rope_jump_check\")\n"
            "                else bool(self.key_config.get(\"fullmap_enable_rope_jump\", True))),\n"
            "            \"fullmap_enable_long_drop\": (\n"
            "                bool(self.fullmap_long_drop_check.isChecked())\n"
            "                if hasattr(self, \"fullmap_long_drop_check\")\n"
            "                else bool(self.key_config.get(\"fullmap_enable_long_drop\", True))),",
            "            \"vital_mode\": (str(self.vital_mode_combo.currentData() or \"color\")\n"
            "                           if hasattr(self, \"vital_mode_combo\")\n"
            "                           else str(self.key_config.get(\"vital_mode\") or \"color\")),\n"
            "            \"fullmap_enable_jump_grab\": (\n"
            "                bool(self.fullmap_jump_grab_check.isChecked())\n"
            "                if hasattr(self, \"fullmap_jump_grab_check\")\n"
            "                else bool(self.key_config.get(\"fullmap_enable_jump_grab\", True))),\n"
            "            \"fullmap_enable_rope_jump\": (\n"
            "                bool(self.fullmap_rope_jump_check.isChecked())\n"
            "                if hasattr(self, \"fullmap_rope_jump_check\")\n"
            "                else bool(self.key_config.get(\"fullmap_enable_rope_jump\", True))),\n"
            "            \"fullmap_enable_long_drop\": (\n"
            "                bool(self.fullmap_long_drop_check.isChecked())\n"
            "                if hasattr(self, \"fullmap_long_drop_check\")\n"
            "                else bool(self.key_config.get(\"fullmap_enable_long_drop\", True))),\n"
            "            \"fullmap_scroll_capture\": (\n"
            "                bool(self.fullmap_scroll_capture_check.isChecked())\n"
            "                if hasattr(self, \"fullmap_scroll_capture_check\")\n"
            "                else bool(self.key_config.get(\"fullmap_scroll_capture\", False))),\n"
            "            \"attack_stall_warn_s\": (\n"
            "                float(self.attack_stall_spin.value())\n"
            "                if hasattr(self, \"attack_stall_spin\")\n"
            "                else float(self.key_config.get(\"attack_stall_warn_s\", 60.0))),\n"
            "            \"away_alert_enabled\": (\n"
            "                bool(self.away_alert_check.isChecked())\n"
            "                if hasattr(self, \"away_alert_check\")\n"
            "                else bool(self.key_config.get(\"away_alert_enabled\", True))),\n"
            "            \"away_alert_after_s\": (\n"
            "                float(self.away_alert_spin.value())\n"
            "                if hasattr(self, \"away_alert_spin\")\n"
            "                else float(self.key_config.get(\"away_alert_after_s\", 300.0))),\n"
            "            \"jz_alert_enabled\": (\n"
            "                bool(self.jz_alert_check.isChecked())\n"
            "                if hasattr(self, \"jz_alert_check\")\n"
            "                else bool(self.key_config.get(\"jz_alert_enabled\", True))),\n"
            "            \"jc_rec_enabled\": (\n"
            "                bool(self.jc_rec_enabled_check.isChecked())\n"
            "                if hasattr(self, \"jc_rec_enabled_check\")\n"
            "                else bool(self.key_config.get(\"jc_rec_enabled\", True))),\n"
            "            \"jc_rec_dir\": (\n"
            "                self.jc_rec_dir_edit.text().strip()\n"
            "                if hasattr(self, \"jc_rec_dir_edit\")\n"
            "                else str(self.key_config.get(\"jc_rec_dir\") or r\"E:\\w11\\自动\\测谎截图\")),",
        ),
        (
            "            # 拟人化参数：界面暂无控件，按字段透传已加载/外部编辑的值，\n"
            "            # 避免界面上改个按键就把这些参数重置成默认值。\n"
            "            **{name: self.key_config.get(name, DEFAULT_KEY_CONFIG[name])\n"
            "               for name in HUMAN_CFG_FIELDS},\n"
            "            \"ui_verbose_log\": self._is_verbose_log_enabled(),\n"
            "            # 全图巡路驻留点拟人化（A+B）：同样透传，避免界面保存把外部改值重置\n"
            "            **{name: self.key_config.get(name, DEFAULT_KEY_CONFIG[name])\n"
            "               for name in FULLMAP_DWELL_CFG_FIELDS},",
            "            **{name: self.key_config.get(name, DEFAULT_KEY_CONFIG[name])\n"
            "               for name in HUMAN_CFG_FIELDS},\n"
            "            \"human_enabled\": (\n"
            "                bool(self.human_enabled_check.isChecked())\n"
            "                if hasattr(self, \"human_enabled_check\")\n"
            "                else bool(self.key_config.get(\"human_enabled\", True))),\n"
            "            \"human_rhythm_enabled\": (\n"
            "                bool(self.human_rhythm_check.isChecked())\n"
            "                if hasattr(self, \"human_rhythm_check\")\n"
            "                else bool(self.key_config.get(\"human_rhythm_enabled\", True))),\n"
            "            \"human_exgauss_enabled\": (\n"
            "                bool(self.human_exgauss_check.isChecked())\n"
            "                if hasattr(self, \"human_exgauss_check\")\n"
            "                else bool(self.key_config.get(\"human_exgauss_enabled\", True))),\n"
            "            \"human_hick_enabled\": (\n"
            "                bool(self.human_hick_check.isChecked())\n"
            "                if hasattr(self, \"human_hick_check\")\n"
            "                else bool(self.key_config.get(\"human_hick_enabled\", True))),\n"
            "            \"human_burst_enabled\": (\n"
            "                bool(self.human_burst_check.isChecked())\n"
            "                if hasattr(self, \"human_burst_check\")\n"
            "                else bool(self.key_config.get(\"human_burst_enabled\", False))),\n"
            "            \"ui_verbose_log\": self._is_verbose_log_enabled(),\n"
            "            **{name: self.key_config.get(name, DEFAULT_KEY_CONFIG[name])\n"
            "               for name in FULLMAP_DWELL_CFG_FIELDS},\n"
            "            \"fullmap_dwell_point_mode\": (\n"
            "                str(self.fullmap_dwell_mode_combo.currentData() or \"arrival_bias\")\n"
            "                if hasattr(self, \"fullmap_dwell_mode_combo\")\n"
            "                else str(self.key_config.get(\"fullmap_dwell_point_mode\", \"arrival_bias\"))),\n"
            "            \"fullmap_roam_prob\": (\n"
            "                float(self.fullmap_roam_prob_spin.value()) / 100.0\n"
            "                if hasattr(self, \"fullmap_roam_prob_spin\")\n"
            "                else float(self.key_config.get(\"fullmap_roam_prob\", 0.75))),",
        ),
        (
            "                   self.patrol_teleport_dist_spin,\n"
            "                   self.patrol_teleport_order_combo,\n"
            "                   self.rest_enabled_check, self.rest_grind_spin,\n"
            "                   self.rest_rest_spin, self.rest_radius_spin,\n"
            "                   self.rest_jump_spin]",
            "                   self.patrol_teleport_dist_spin,\n"
            "                   self.patrol_teleport_order_combo,\n"
            "                   self.vital_mode_combo]",
        ),
        (
            "            self.potion_enabled_check.setChecked(\n"
            "                bool(data.get(\"potion_enabled\", False)))",
            "            self.potion_enabled_check.setChecked(\n"
            "                bool(data.get(\"potion_enabled\", False)))\n"
            "            _vm_idx = self.vital_mode_combo.findData(\n"
            "                str(data.get(\"vital_mode\") or \"color\").strip().lower())\n"
            "            self.vital_mode_combo.setCurrentIndex(_vm_idx if _vm_idx >= 0 else 0)",
        ),
        (
            "            self.platform_center = dict(data.get(\"platform_center\") or {})\n"
            "            self.rest_point = dict(data.get(\"rest_point\") or {})\n"
            "            self.rest_enabled_check.setChecked(\n"
            "                bool(data.get(\"rest_enabled\", False)))\n"
            "            self.group_enemy_check.setChecked(\n"
            "                bool(data.get(\"group_enemy_enabled\", False)))\n"
            "            self.rest_grind_spin.setValue(int(data.get(\"rest_grind_s\", 300)))\n"
            "            self.rest_rest_spin.setValue(int(data.get(\"rest_rest_s\", 60)))\n"
            "            self.rest_radius_spin.setValue(float(data.get(\"rest_radius_px\", 6.0)))\n"
            "            self.rest_jump_spin.setValue(\n"
            "                float(data.get(\"rest_jump_start_px\", 40.0)))",
            "            self.platform_center = dict(data.get(\"platform_center\") or {})\n"
            "            self.group_enemy_check.setChecked(\n"
            "                bool(data.get(\"group_enemy_enabled\", False)))",
        ),
        (
            "        self._sync_patrol_teleport_enabled()\n"
            "        self._refresh_rest_marker()",
            "        self._sync_patrol_teleport_enabled()",
        ),
        (
            "        if hasattr(self, \"reconnect_password_edit\"):\n"
            "            self.reconnect_password_edit.clear()\n"
            "            self.reconnect_password_edit.setPlaceholderText(\n"
            "                \"已保存 DPAPI 密文；留空保持不变\"\n"
            "                if data.get(\"reconnect_password_dpapi\") else\n"
            "                \"输入后仅保存当前 Windows 用户的 DPAPI 密文\")\n",
            "",
        ),
        (
            "        self.platform_center = dict(data.get(\"platform_center\") or {})\n"
            "        self.rest_point = dict(data.get(\"rest_point\") or {})\n"
            "        self._refresh_platform_marker()\n"
            "        self._refresh_rest_marker()",
            "        self.platform_center = dict(data.get(\"platform_center\") or {})\n"
            "        self._refresh_platform_marker()",
        ),
        (
            "    # ---- UGP1 断线提醒（企业微信） ---- #\n"
            "    def _handle_ugp1_notify_state(self, state: str, detail: str) -> None:\n"
            "        \"\"\"只在“连过之后又断开且持续 3s 未恢复”时提醒，避免自动重连抖动刷屏。\"\"\"\n"
            "        if state == \"connected\":\n"
            "            was_alerted = self._ugp1_alert_sent\n"
            "            self._ugp1_down_timer.stop()\n"
            "            self._ugp1_alert_pending = False\n"
            "            self._ugp1_alert_sent = False\n"
            "            self._ugp1_was_connected = True\n"
            "            if was_alerted:\n"
            "                self._notify_ugp1_async(\"OBS 脚本桥接已恢复\", \"[桥接恢复]\")\n"
            "            return\n"
            "        if state != \"disconnected\":\n"
            "            return                    # connecting：重连中，不改变上面的判定\n"
            "        if self._ugp1_mute_notify:\n"
            "            # 手动断开 / 停止脚本 / F12 / 关窗 / start 内部重连：主动停止，不提醒\n"
            "            self._ugp1_down_timer.stop()\n"
            "            self._ugp1_alert_pending = False\n"
            "            self._ugp1_alert_sent = False\n"
            "            self._ugp1_was_connected = False\n"
            "            return\n"
            "        if not self._ugp1_was_connected:\n"
            "            return                    # 从未连上过：初次连接失败不提醒\n"
            "        self._ugp1_was_connected = False\n"
            "        self._ugp1_alert_pending = True\n"
            "        self._ugp1_down_detail = str(detail or \"\")\n"
            "        self._ugp1_down_timer.start(UGP1_DOWN_DEBOUNCE_MS)\n"
            "\n"
            "    def _on_ugp1_down_timeout(self) -> None:\n"
            "        \"\"\"断开已持续 3s：仍然没连上才发一条；60s 内不重复发。\"\"\"\n"
            "        if not self._ugp1_alert_pending:\n"
            "            return\n"
            "        self._ugp1_alert_pending = False\n"
            "        if self.ugp1.state == \"connected\":\n"
            "            return\n"
            "        now = time.monotonic()\n"
            "        if now - self._ugp1_last_alert_at < UGP1_ALERT_COOLDOWN_S:\n"
            "            self._log_script(\"[UGP1] 断线已持续 3s，但距上次提醒不足 60s，本次不重复发送\")\n"
            "            return\n"
            "        self._ugp1_last_alert_at = now\n"
            "        self._ugp1_alert_sent = True\n"
            "        detail = f\"（{self._ugp1_down_detail}）\" if self._ugp1_down_detail else \"\"\n"
            "        self._notify_ugp1_async(f\"OBS 脚本桥接已断开{detail}\", \"[桥接]\")",
            "    # ---- UGP1 断线提醒（企业微信，持续断开 2 分钟后通知） ---- #\n"
            "    def _handle_ugp1_notify_state(self, state: str, detail: str) -> None:\n"
            "        \"\"\"已连接后若退回 listening 或 disconnected 且持续 2 分钟未恢复，发企业微信提醒。\"\"\"\n"
            "        if state == \"connected\":\n"
            "            was_alerted = self._ugp1_alert_sent\n"
            "            self._ugp1_down_timer.stop()\n"
            "            self._ugp1_alert_pending = False\n"
            "            self._ugp1_alert_sent = False\n"
            "            self._ugp1_was_connected = True\n"
            "            if was_alerted:\n"
            "                self._notify_ugp1_async(\"OBS 脚本桥接已恢复连接\", \"[桥接恢复]\")\n"
            "            return\n"
            "        if state not in (\"disconnected\", \"listening\"):\n"
            "            return                    # connecting：握手中，不改变上面的判定\n"
            "        if self._ugp1_mute_notify:\n"
            "            # 手动断开 / 停止脚本 / F12 / 关窗 / start 内部重连：主动停止，不提醒\n"
            "            self._ugp1_down_timer.stop()\n"
            "            self._ugp1_alert_pending = False\n"
            "            self._ugp1_alert_sent = False\n"
            "            self._ugp1_was_connected = False\n"
            "            return\n"
            "        if not self._ugp1_was_connected:\n"
            "            return                    # 从未连上过：初次等待连接不提醒\n"
            "        if self._ugp1_alert_pending:\n"
            "            self._ugp1_down_detail = str(detail or self._ugp1_down_detail or \"\")\n"
            "            return                    # 已在 2 分钟倒计时中，不重置计时器\n"
            "        self._ugp1_was_connected = False\n"
            "        self._ugp1_alert_pending = True\n"
            "        self._ugp1_down_detail = str(detail or \"\")\n"
            "        self._ugp1_down_timer.start(UGP1_DOWN_DEBOUNCE_MS)\n"
            "\n"
            "    def _on_ugp1_down_timeout(self) -> None:\n"
            "        \"\"\"断开已持续 2 分钟：仍然没连上才发一条；60s 内不重复发。\"\"\"\n"
            "        if not self._ugp1_alert_pending:\n"
            "            return\n"
            "        self._ugp1_alert_pending = False\n"
            "        if self.ugp1.state == \"connected\":\n"
            "            return\n"
            "        now = time.monotonic()\n"
            "        if now - self._ugp1_last_alert_at < UGP1_ALERT_COOLDOWN_S:\n"
            "            self._log_script(\"[桥接] 断线已持续 2 分钟，但距上次提醒不足 60s，本次不重复发送\")\n"
            "            return\n"
            "        self._ugp1_last_alert_at = now\n"
            "        self._ugp1_alert_sent = True\n"
            "        detail = f\"（{self._ugp1_down_detail}）\" if self._ugp1_down_detail else \"\"\n"
            "        self._notify_ugp1_async(f\"OBS 脚本桥接已断开超过 2 分钟{detail}\", \"[桥接]\")",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 9. examples/demo_follow_me_config.py: 移除 rest/reconnect 读取，接入新告警与录像配置
    # ------------------------------------------------------------------ #
    changed += int(patch_file("examples/demo_follow_me_config.py", [
        (
            "    # 全图巡路：阶段3 开关 / 地图 id / VERIFY 参数（key_config 可覆盖）\n"
            "    reconnect_on = data.get(\"reconnect_enabled\", CONFIG[\"reconnect_enabled\"])\n"
            "    if isinstance(reconnect_on, str):\n"
            "        reconnect_on = reconnect_on.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "    CONFIG[\"reconnect_enabled\"] = bool(reconnect_on)\n"
            "    login_mode = str(data.get(\"reconnect_login_mode\") or \"auto\").strip().lower()\n"
            "    if login_mode in (\"auto\", \"official\", \"classic\"):\n"
            "        CONFIG[\"reconnect_login_mode\"] = login_mode\n"
            "    CONFIG[\"reconnect_account\"] = str(data.get(\"reconnect_account\") or \"\")\n"
            "    token = str(data.get(\"reconnect_password_dpapi\") or \"\")\n"
            "    CONFIG[\"reconnect_password_dpapi\"] = token if token.startswith(\"dpapi1:\") else \"\"\n"
            "    CONFIG[\"reconnect_template_dir\"] = str(data.get(\"reconnect_template_dir\") or \"\")\n"
            "    try:\n"
            "        CONFIG[\"reconnect_match_threshold\"] = max(\n"
            "            0.30, min(0.99, float(data.get(\"reconnect_match_threshold\", 0.78))))\n"
            "    except (TypeError, ValueError):\n"
            "        pass",
            "    # 全图巡路：阶段3 开关 / 地图 id / VERIFY 参数（key_config 可覆盖）",
        ),
        (
            "    # 休息点：开关 / 坐标（仿平台中心写法）/ 两个时长基准\n"
            "    rest_on = data.get(\"rest_enabled\", CONFIG[\"rest_enabled\"])\n"
            "    if isinstance(rest_on, str):\n"
            "        rest_on = rest_on.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "    CONFIG[\"rest_enabled\"] = bool(rest_on)\n"
            "    rest_pt = data.get(\"rest_point\")\n"
            "    if isinstance(rest_pt, dict):\n"
            "        def _rnum(name):\n"
            "            try:\n"
            "                val = rest_pt.get(name)\n"
            "                return None if val is None else float(val)\n"
            "            except (TypeError, ValueError):\n"
            "                return None\n"
            "        try:\n"
            "            rzw = max(0, int(rest_pt.get(\"zone_w\") or 0))\n"
            "            rzh = max(0, int(rest_pt.get(\"zone_h\") or 0))\n"
            "        except (TypeError, ValueError):\n"
            "            rzw = rzh = 0\n"
            "        CONFIG[\"rest_point\"] = {\n"
            "            \"x\": _rnum(\"x\"), \"y\": _rnum(\"y\"),\n"
            "            \"nx\": _rnum(\"nx\"), \"ny\": _rnum(\"ny\"),\n"
            "            \"zone_w\": rzw, \"zone_h\": rzh,\n"
            "        }\n"
            "    for field in (\"rest_grind_s\", \"rest_rest_s\"):\n"
            "        try:\n"
            "            CONFIG[field] = max(\n"
            "                1.0, min(86400.0, float(data.get(field, CONFIG[field]))))\n"
            "        except (TypeError, ValueError):\n"
            "            pass\n"
            "    try:\n"
            "        CONFIG[\"rest_arrive_px\"] = max(\n"
            "            0.5, min(200.0, float(data.get(\"rest_arrive_px\",\n"
            "                                           CONFIG[\"rest_arrive_px\"]))))\n"
            "    except (TypeError, ValueError):\n"
            "        pass\n"
            "    try:\n"
            "        CONFIG[\"rest_radius_px\"] = max(\n"
            "            0.5, min(100.0, float(data.get(\"rest_radius_px\",\n"
            "                                           CONFIG[\"rest_radius_px\"]))))\n"
            "    except (TypeError, ValueError):\n"
            "        pass\n"
            "    try:\n"
            "        CONFIG[\"rest_jump_start_px\"] = max(\n"
            "            0.0, min(1000.0, float(data.get(\"rest_jump_start_px\",\n"
            "                                            CONFIG[\"rest_jump_start_px\"]))))\n"
            "    except (TypeError, ValueError):\n"
            "        pass\n"
            "    try:\n"
            "        CONFIG[\"rest_jitter_pct\"] = max(\n"
            "            0.0, min(0.9, float(data.get(\"rest_jitter_pct\",\n"
            "                                         CONFIG[\"rest_jitter_pct\"]))))\n"
            "    except (TypeError, ValueError):\n"
            "        pass",
            "    # 告警开关与阈值 + 测谎录像配置（主界面可配）\n"
            "    for _af, _lo, _hi in ((\"attack_stall_warn_s\", 5.0, 3600.0),\n"
            "                          (\"away_alert_after_s\", 5.0, 86400.0)):\n"
            "        if _af in data:\n"
            "            try:\n"
            "                CONFIG[_af] = max(_lo, min(_hi, float(data.get(_af))))\n"
            "            except (TypeError, ValueError):\n"
            "                pass\n"
            "    for _abf in (\"away_alert_enabled\", \"jz_alert_enabled\", \"jc_rec_enabled\"):\n"
            "        if _abf in data:\n"
            "            _abv = data.get(_abf)\n"
            "            if isinstance(_abv, str):\n"
            "                _abv = _abv.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "            CONFIG[_abf] = bool(_abv)\n"
            "    _jdir = str(data.get(\"jc_rec_dir\") or \"\").strip()\n"
            "    if _jdir:\n"
            "        CONFIG[\"jc_rec_dir\"] = _jdir",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 10. examples/demo_follow_me_main.py: 移除断线重连与休息点状态机调用
    # ------------------------------------------------------------------ #
    changed += int(patch_file("examples/demo_follow_me_main.py", [
        (
            "    reconnect = None\n"
            "    reconnect_live = {\"snap\": None, \"mm\": None}\n"
            "    if CONFIG.get(\"reconnect_enabled\"):\n"
            "        try:\n"
            "            from reconnect_fsm import ReconnectController\n"
            "\n"
            "            def _reconnect_map_ready():\n"
            "                snap = reconnect_live.get(\"snap\")\n"
            "                mm = reconnect_live.get(\"mm\")\n"
            "                if snap is None or mm is None or getattr(mm, \"me\", None) is None:\n"
            "                    return False\n"
            "                return any(\n"
            "                    str(getattr(d, \"name\", \"\") or \"\").lower().startswith(REALME)\n"
            "                    and float(getattr(d, \"conf\", 0.0) or 0.0) >= MIN_CONF\n"
            "                    for d in (getattr(snap, \"detections\", None) or ()))\n"
            "\n"
            "            template_dir = str(CONFIG.get(\"reconnect_template_dir\") or \"\").strip()\n"
            "            if not template_dir:\n"
            "                base = (os.path.dirname(_KEY_CONFIG_PATH) if _KEY_CONFIG_PATH\n"
            "                        else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
            "                template_dir = os.path.join(base, \"reconnect_templates\")\n"
            "            grabber = getattr(_scr_api, \"grab_recognized\", None) if _scr_api else None\n"
            "\n"
            "            def _reconnect_frame_origin():\n"
            "                info = _scr_api.info() if _scr_api else {}\n"
            "                client = info.get(\"client\")\n"
            "                roi = _scr_api.recognized_rect() if _scr_api else None\n"
            "                if info.get(\"mode\") == \"window\" and client and roi:\n"
            "                    return int(roi[0]) - int(client[0]), int(roi[1]) - int(client[1])\n"
            "                return (0, 0)\n"
            "\n"
            "            def _reconnect_release(reason):\n"
            "                _release_inputs(state, reason)\n"
            "                motion = globals().get(\"_FULLMAP_MOTION\")\n"
            "                driver = getattr(motion, \"driver\", None)\n"
            "                if driver is not None and hasattr(driver, \"_held\"):\n"
            "                    driver._held = None\n"
            "\n"
            "            reconnect = ReconnectController(\n"
            "                CONFIG, kb, ms, grabber or (lambda: None),\n"
            "                _reconnect_release, log,\n"
            "                map_ready=_reconnect_map_ready, frame_origin=_reconnect_frame_origin,\n"
            "                sleep_fn=sleep)\n"
            "        except Exception as exc:\n"
            "            log(f\"[重连] 初始化失败，本次不自动重连：{type(exc).__name__}: {exc}\")\n",
            "",
        ),
        (
            "            reconnect_live[\"snap\"] = snap\n"
            "            reconnect_live[\"mm\"] = mm\n"
            "            if reconnect is not None and reconnect.tick():\n"
            "                timed.release_due(state, force=True)\n"
            "                _release_inputs(state, \"断线重连接管：停止战斗/巡路\")\n"
            "                _reset_jump_state(state, \"断线重连接管\")\n"
            "                _reset_transient_combat_and_motion_state(state)\n"
            "                state.pop(\"realme_still_since\", None)\n"
            "                state.pop(\"realme_still_pos\", None)\n"
            "                state.pop(\"ml_still_deadline\", None)\n"
            "                state[\"away_since\"] = None\n"
            "                state[\"away_alerted\"] = False\n"
            "                state[\"away_inside_since\"] = None\n"
            "                _poll_sleep()\n"
            "                continue\n",
            "",
        ),
        (
            "            # 休息点状态机：启用且处于「前往/休息中」时接管本帧；\n"
            "            # 关闭或仍处挂机阶段返回 False，完全走下面的原有分支。\n"
            "            # 全图巡路阶段1 不接管（休息点会按键，阶段1 禁止）。\n"
            "            if mode != \"patrol\" and _rest_tick(state, snap, mm, settings):\n"
            "                timed.poll(state[\"z_held\"], state.get(\"jc_suppress\", False),\n"
            "                           state.get(\"atk_key_held\"), state=state)\n"
            "                _poll_sleep()\n"
            "                continue\n",
            "",
        ),
    ]))

    return changed


def run_verify() -> None:
    print("[VERIFY] Running examples/fullmap_motion.py ...")
    subprocess.run([sys.executable, str(ROOT / "examples" / "fullmap_motion.py")], check=True)

    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "examples"))

    from app import key_config
    c = key_config._coerce({
        "fullmap_scroll_capture": True,
        "attack_stall_warn_s": 90,
        "away_alert_enabled": False,
        "away_alert_after_s": 180,
        "jz_alert_enabled": False,
        "jc_rec_enabled": False,
        "jc_rec_dir": r"D:\\rec",
        # 旧字段透传不应报错且不再输出
        "rest_enabled": True,
        "reconnect_enabled": True,
    })
    assert c["fullmap_scroll_capture"] is True
    assert c["attack_stall_warn_s"] == 90.0
    assert c["away_alert_enabled"] is False
    assert c["away_alert_after_s"] == 180.0
    assert c["jz_alert_enabled"] is False
    assert c["jc_rec_enabled"] is False
    assert c["jc_rec_dir"] == r"D:\\rec"
    assert "rest_enabled" not in c
    assert "reconnect_enabled" not in c

    shared_src = (ROOT / "app" / "main_window_shared.py").read_text(encoding="utf-8")
    assert "UGP1_DOWN_DEBOUNCE_MS = 120000" in shared_src
    cap_src = (ROOT / "app" / "main_window_capture.py").read_text(encoding="utf-8")
    assert 'if state not in ("disconnected", "listening"):' in cap_src
    assert "OBS 脚本桥接已断开超过 2 分钟" in cap_src
    ui_src = (ROOT / "app" / "main_window_ui.py").read_text(encoding="utf-8")
    assert "stats_table" not in ui_src
    assert "g_canvas_rest" not in ui_src
    assert "reconnect_account_edit" not in ui_src
    assert "wechat_webhook_edit" in ui_src
    assert "fullmap_scroll_capture_check" in ui_src
    assert "vital_mode_combo" in ui_src
    assert "human_enabled_check" in ui_src
    assert "jc_rec_dir_edit" in ui_src

    print("[PASS] Batch 3 UI cleanup & config assertions passed.")


def main() -> None:
    print(f"[ROOT] {ROOT}")
    changed = apply_all()
    print(f"DONE: 10 files checked & compiled ({changed} updated).")
    if "--verify" in sys.argv:
        run_verify()


if __name__ == "__main__":
    main()
