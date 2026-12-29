#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Batch 4 补丁：地图数据目录去硬编码 + 第二类全部高频开关上移主界面。

包含：
1. 画布视图：地图数据目录（fullmap_data_dir，兼容 data 根目录或 maps 子目录，主程序与脚本统一读取）+ 全图巡路边走边打开关（fullmap_combat_enabled）。
2. 屏幕与识别：HUD 遮罩开关 + 底部遮挡像素（hud_mask_enabled / hud_mask_bottom_px）+ 主角放大区开关（realme_zoom_enabled）。
3. 按键：静止看门狗停机时长（realme_still_stop_s，0=关闭）+ 攻击间隙随机鼠标开关（attack_mouse_enabled）。
4. 自动化：仅测谎监督模式（normal_enable 反向开关）、测谎企业微信提醒开关（jc_alert_enabled）、测谎结束自动按 ESC 开关（jc_result_esc_enabled / bridge_esc_enabled）。
"""

from __future__ import annotations

import py_compile
import subprocess
import sys
from pathlib import Path


def _detect_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here, here.parent, Path.cwd()):
        if ((cand / "app" / "key_config.py").is_file()
                and (cand / "examples" / "demo_follow_me_minimap.py").is_file()):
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
    # 1. app/key_config.py: 新增配置字段与 _coerce 校验
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/key_config.py", [
        (
            "    \"fullmap_scroll_capture\": False,              # 画布视图：采集卷轴拼接素材（落盘截图）\n",
            "    \"fullmap_scroll_capture\": False,              # 画布视图：采集卷轴拼接素材（落盘截图）\n"
            "    \"fullmap_data_dir\": r\"E:\\w11\\XUEXI\\mxdjson\\data\",  # 地图数据目录（兼容 data 或 data/maps）\n"
            "    \"fullmap_combat_enabled\": True,               # 全图巡路边走边打开关\n"
            "    \"realme_still_stop_s\": 120.0,                 # 静止看门狗停机时长（秒，0=关闭）\n"
            "    \"attack_mouse_enabled\": True,                 # 攻击间隙随机鼠标微抖/游走开关\n"
            "    \"normal_enable\": True,                        # False=仅测谎监督模式（不打怪/不移动）\n"
            "    \"jc_alert_enabled\": True,                     # 测谎企业微信提醒开关\n"
            "    \"jc_result_esc_enabled\": True,                # 测谎结束自动按 ESC 开关\n",
        ),
        (
            "        \"fullmap_map_id\": \"\",\n"
            "        \"fullmap_map_json\": \"\",",
            "        \"fullmap_map_id\": \"\",\n"
            "        \"fullmap_map_json\": \"\",\n"
            "        \"fullmap_data_dir\": str(DEFAULT_KEY_CONFIG[\"fullmap_data_dir\"]),\n"
            "        \"fullmap_combat_enabled\": bool(DEFAULT_KEY_CONFIG[\"fullmap_combat_enabled\"]),\n"
            "        \"realme_zoom_enabled\": bool(DEFAULT_KEY_CONFIG[\"realme_zoom_enabled\"]),\n"
            "        \"realme_still_stop_s\": float(DEFAULT_KEY_CONFIG[\"realme_still_stop_s\"]),\n"
            "        \"attack_mouse_enabled\": bool(DEFAULT_KEY_CONFIG[\"attack_mouse_enabled\"]),\n"
            "        \"normal_enable\": bool(DEFAULT_KEY_CONFIG[\"normal_enable\"]),\n"
            "        \"jc_alert_enabled\": bool(DEFAULT_KEY_CONFIG[\"jc_alert_enabled\"]),\n"
            "        \"jc_result_esc_enabled\": bool(DEFAULT_KEY_CONFIG[\"jc_result_esc_enabled\"]),",
        ),
        (
            "    out[\"fullmap_map_id\"] = str(data.get(\"fullmap_map_id\") or \"\").strip()[:32]\n"
            "    out[\"fullmap_map_json\"] = str(data.get(\"fullmap_map_json\") or \"\").strip()[:512]",
            "    out[\"fullmap_map_id\"] = str(data.get(\"fullmap_map_id\") or \"\").strip()[:32]\n"
            "    out[\"fullmap_map_json\"] = str(data.get(\"fullmap_map_json\") or \"\").strip()[:512]\n"
            "    _fdir = str(data.get(\"fullmap_data_dir\") or \"\").strip()[:512]\n"
            "    if _fdir:\n"
            "        out[\"fullmap_data_dir\"] = _fdir",
        ),
        (
            "    for _ef in (\"allow_local_fallback\",\n"
            "                \"hud_mask_enabled\",\n"
            "                \"fullmap_enable_jump_grab\", \"fullmap_enable_rope_jump\",\n"
            "                \"fullmap_enable_long_drop\", \"fullmap_scroll_capture\",\n"
            "                \"away_alert_enabled\", \"jz_alert_enabled\", \"jc_rec_enabled\"):",
            "    for _ef in (\"allow_local_fallback\",\n"
            "                \"hud_mask_enabled\", \"realme_zoom_enabled\",\n"
            "                \"fullmap_enable_jump_grab\", \"fullmap_enable_rope_jump\",\n"
            "                \"fullmap_enable_long_drop\", \"fullmap_scroll_capture\",\n"
            "                \"fullmap_combat_enabled\", \"attack_mouse_enabled\",\n"
            "                \"normal_enable\", \"jc_alert_enabled\", \"jc_result_esc_enabled\",\n"
            "                \"away_alert_enabled\", \"jz_alert_enabled\", \"jc_rec_enabled\"):",
        ),
        (
            "    out[\"away_alert_after_s\"] = _finite_float(\n"
            "        data.get(\"away_alert_after_s\", out[\"away_alert_after_s\"]),\n"
            "        out[\"away_alert_after_s\"], 5.0, 86400.0)",
            "    out[\"away_alert_after_s\"] = _finite_float(\n"
            "        data.get(\"away_alert_after_s\", out[\"away_alert_after_s\"]),\n"
            "        out[\"away_alert_after_s\"], 5.0, 86400.0)\n"
            "    out[\"realme_still_stop_s\"] = _finite_float(\n"
            "        data.get(\"realme_still_stop_s\", out[\"realme_still_stop_s\"]),\n"
            "        out[\"realme_still_stop_s\"], 0.0, 86400.0)",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 2. app/main_window_ui.py: 在四个标签页添加对应控件
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_ui.py", [
        (
            "        dev_row.addWidget(self.infer_device, 1)\n"
            "        v.addLayout(dev_row)",
            "        dev_row.addWidget(self.infer_device, 1)\n"
            "        v.addLayout(dev_row)\n"
            "\n"
            "        hud_row = QHBoxLayout()\n"
            "        self.hud_mask_check = QCheckBox(\"HUD 遮罩\")\n"
            "        self.hud_mask_check.setChecked(\n"
            "            bool(self.key_config.get(\"hud_mask_enabled\", True)))\n"
            "        self.hud_mask_check.setToolTip(\"送检副本遮挡小地图/血蓝条，减少误检\")\n"
            "        self.hud_mask_check.toggled.connect(self._save_key_config_now)\n"
            "        self.hud_bottom_spin = QSpinBox()\n"
            "        self.hud_bottom_spin.setRange(0, 240)\n"
            "        self.hud_bottom_spin.setSingleStep(10)\n"
            "        self.hud_bottom_spin.setSuffix(\" px\")\n"
            "        self.hud_bottom_spin.setFixedWidth(72)\n"
            "        self.hud_bottom_spin.setValue(\n"
            "            int(self.key_config.get(\"hud_mask_bottom_px\", 0) or 0))\n"
            "        self.hud_bottom_spin.setToolTip(\"额外遮挡底部快捷栏像素高度（0=不遮挡）\")\n"
            "        self.hud_bottom_spin.valueChanged.connect(self._save_key_config_now)\n"
            "        self.realme_zoom_check = QCheckBox(\"主角放大区\")\n"
            "        self.realme_zoom_check.setChecked(\n"
            "            bool(self.key_config.get(\"realme_zoom_enabled\", True)))\n"
            "        self.realme_zoom_check.setToolTip(\"outer 漏检/低置信时对主角局部二次高分辨率推理\")\n"
            "        self.realme_zoom_check.toggled.connect(self._save_key_config_now)\n"
            "        self._wheel_safe(self.hud_bottom_spin)\n"
            "        hud_row.addWidget(self.hud_mask_check)\n"
            "        hud_row.addWidget(QLabel(\"底遮\"))\n"
            "        hud_row.addWidget(self.hud_bottom_spin)\n"
            "        hud_row.addWidget(self.realme_zoom_check)\n"
            "        hud_row.addStretch(1)\n"
            "        v.addLayout(hud_row)",
        ),
        (
            "        # 全图巡路：地图搜索（模糊匹配名称库）→ 下拉选择 → 写入 fullmap_map_id\n"
            "        self.map_search_edit = QLineEdit()",
            "        # 全图巡路：地图数据目录（兼容 data 根目录或 data/maps 目录）\n"
            "        mdir_row = QHBoxLayout()\n"
            "        self.fullmap_data_dir_edit = QLineEdit(\n"
            "            str(self.key_config.get(\"fullmap_data_dir\") or r\"E:\\w11\\XUEXI\\mxdjson\\data\"))\n"
            "        self.fullmap_data_dir_edit.setPlaceholderText(\"地图数据目录（含 maps/ 与 client/）\")\n"
            "        self.fullmap_data_dir_edit.setToolTip(\n"
            "            \"可填 data 根目录（自动读 maps/<id>.json 与 client/local_maps.json），\\n\"\n"
            "            \"也可直接填 maps 目录。修改后立即刷新地图库与拓扑缓存。\")\n"
            "        self.fullmap_data_dir_edit.editingFinished.connect(self._on_fullmap_data_dir_changed)\n"
            "        self.btn_fullmap_data_dir = QPushButton(\"浏览…\")\n"
            "        self.btn_fullmap_data_dir.clicked.connect(self._browse_fullmap_data_dir)\n"
            "        mdir_row.addWidget(self.fullmap_data_dir_edit, 1)\n"
            "        mdir_row.addWidget(self.btn_fullmap_data_dir)\n"
            "        canvas_form.addRow(\"地图数据目录\", mdir_row)\n"
            "\n"
            "        # 全图巡路：地图搜索（模糊匹配名称库）→ 下拉选择 → 写入 fullmap_map_id\n"
            "        self.map_search_edit = QLineEdit()",
        ),
        (
            "        canvas_form.addRow(\"卷轴采集\", self.fullmap_scroll_capture_check)",
            "        canvas_form.addRow(\"卷轴采集\", self.fullmap_scroll_capture_check)\n"
            "\n"
            "        self.fullmap_combat_check = QCheckBox(\"全图巡路边走边打（取消=纯跑图测路线）\")\n"
            "        self.fullmap_combat_check.setChecked(\n"
            "            bool(self.key_config.get(\"fullmap_combat_enabled\", True)))\n"
            "        self.fullmap_combat_check.setToolTip(\"取消勾选后全图巡路不打怪，只按拓扑跑图测试路线；脚本重启生效\")\n"
            "        self.fullmap_combat_check.toggled.connect(self._save_key_config_now)\n"
            "        canvas_form.addRow(\"巡路战斗\", self.fullmap_combat_check)",
        ),
        (
            "        rhy_row2.addWidget(self.human_burst_check)\n"
            "        rhy_row2.addStretch(1)\n"
            "        v_hum.addLayout(rhy_row2)",
            "        rhy_row2.addWidget(self.human_burst_check)\n"
            "        rhy_row2.addStretch(1)\n"
            "        v_hum.addLayout(rhy_row2)\n"
            "\n"
            "        self.attack_mouse_check = QCheckBox(\"攻击间隙随机鼠标微抖/游走\")\n"
            "        self.attack_mouse_check.setChecked(\n"
            "            bool(self.key_config.get(\"attack_mouse_enabled\", True)))\n"
            "        self.attack_mouse_check.setToolTip(\"打怪间隙未按住攻击键时小幅随机移动鼠标；取消可排查鼠标问题\")\n"
            "        self.attack_mouse_check.toggled.connect(self._save_key_config_now)\n"
            "        v_hum.addWidget(self.attack_mouse_check)",
        ),
        (
            "        alert_form.addRow(\"停手看门狗\", self.attack_stall_spin)",
            "        alert_form.addRow(\"停手看门狗\", self.attack_stall_spin)\n"
            "\n"
            "        self.still_stop_spin = QSpinBox()\n"
            "        self.still_stop_spin.setRange(0, 86400)\n"
            "        self.still_stop_spin.setSingleStep(30)\n"
            "        self.still_stop_spin.setSuffix(\" s\")\n"
            "        self.still_stop_spin.setValue(\n"
            "            int(round(float(self.key_config.get(\"realme_still_stop_s\", 120.0)))))\n"
            "        self.still_stop_spin.setToolTip(\"小地图黄点连续不动超过该时长则自动停机（0=关闭，站桩图可设 0）\")\n"
            "        self.still_stop_spin.valueChanged.connect(self._save_key_config_now)\n"
            "        alert_form.addRow(\"静止停机\", self.still_stop_spin)",
        ),
        (
            "        self._wheel_safe(self.attack_stall_spin, self.away_alert_spin)",
            "        self._wheel_safe(self.attack_stall_spin, self.still_stop_spin, self.away_alert_spin)",
        ),
        (
            "        ntf_form.addRow(\"企业微信链接\", wh_row)",
            "        ntf_form.addRow(\"企业微信链接\", wh_row)\n"
            "\n"
            "        self.only_jc_mode_check = QCheckBox(\"仅测谎监督模式（不打怪/不移动，仅测谎接管与录像）\")\n"
            "        self.only_jc_mode_check.setChecked(\n"
            "            not bool(self.key_config.get(\"normal_enable\", True)))\n"
            "        self.only_jc_mode_check.setToolTip(\"勾选后脚本只监督测谎小游戏与录像，不执行任何挂机打怪或移动；重启生效\")\n"
            "        self.only_jc_mode_check.toggled.connect(self._save_key_config_now)\n"
            "        ntf_form.addRow(\"\", self.only_jc_mode_check)\n"
            "\n"
            "        jc_row = QHBoxLayout()\n"
            "        self.jc_alert_check = QCheckBox(\"测谎企业微信提醒\")\n"
            "        self.jc_alert_check.setChecked(\n"
            "            bool(self.key_config.get(\"jc_alert_enabled\", True)))\n"
            "        self.jc_alert_check.toggled.connect(self._save_key_config_now)\n"
            "        self.jc_esc_check = QCheckBox(\"测谎结束自动按 ESC\")\n"
            "        self.jc_esc_check.setChecked(\n"
            "            bool(self.key_config.get(\"jc_result_esc_enabled\", True)))\n"
            "        self.jc_esc_check.setToolTip(\"同时控制脚本侧与桥接侧在测谎结束后的自动 ESC 收尾\")\n"
            "        self.jc_esc_check.toggled.connect(self._save_key_config_now)\n"
            "        jc_row.addWidget(self.jc_alert_check)\n"
            "        jc_row.addWidget(self.jc_esc_check)\n"
            "        jc_row.addStretch(1)\n"
            "        ntf_form.addRow(\"测谎选项\", jc_row)",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 3. app/main_window_script.py: 地图数据目录浏览与刷新回调
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_script.py", [
        (
            "    def _browse_jc_rec_dir(self) -> None:\n"
            "        cur = (self.jc_rec_dir_edit.text().strip()\n"
            "               if hasattr(self, \"jc_rec_dir_edit\") else \"\") or app_dir()\n"
            "        picked = QFileDialog.getExistingDirectory(self, \"选择测谎录像保存目录\", cur)\n"
            "        if picked and hasattr(self, \"jc_rec_dir_edit\"):\n"
            "            self.jc_rec_dir_edit.setText(picked)\n"
            "            self._save_key_config_now()",
            "    def _browse_jc_rec_dir(self) -> None:\n"
            "        cur = (self.jc_rec_dir_edit.text().strip()\n"
            "               if hasattr(self, \"jc_rec_dir_edit\") else \"\") or app_dir()\n"
            "        picked = QFileDialog.getExistingDirectory(self, \"选择测谎录像保存目录\", cur)\n"
            "        if picked and hasattr(self, \"jc_rec_dir_edit\"):\n"
            "            self.jc_rec_dir_edit.setText(picked)\n"
            "            self._save_key_config_now()\n"
            "\n"
            "    def _browse_fullmap_data_dir(self) -> None:\n"
            "        cur = (self.fullmap_data_dir_edit.text().strip()\n"
            "               if hasattr(self, \"fullmap_data_dir_edit\") else \"\") or app_dir()\n"
            "        picked = QFileDialog.getExistingDirectory(self, \"选择地图数据目录（data 或 maps）\", cur)\n"
            "        if picked and hasattr(self, \"fullmap_data_dir_edit\"):\n"
            "            self.fullmap_data_dir_edit.setText(picked)\n"
            "            self._on_fullmap_data_dir_changed()\n"
            "\n"
            "    def _on_fullmap_data_dir_changed(self) -> None:\n"
            "        self._map_lib = None\n"
            "        self._map_meta_cache = None\n"
            "        self._platform_graph_cache = None\n"
            "        self._save_key_config_now()\n"
            "        if hasattr(self, \"map_search_edit\") and self.map_search_edit.text().strip():\n"
            "            self._on_map_search_changed(self.map_search_edit.text())\n"
            "        if hasattr(self, \"_refresh_platform_filter\"):\n"
            "            self._refresh_platform_filter()",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 4. app/main_window_minimap.py: 统一按 fullmap_data_dir 查找地图库与拓扑 JSON
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_minimap.py", [
        (
            "            \"fullmap_map_id\": (self.key_config.get(\"fullmap_map_id\") or \"\"),\n"
            "            \"fullmap_map_json\": (self.key_config.get(\"fullmap_map_json\") or \"\"),",
            "            \"fullmap_map_id\": (self.key_config.get(\"fullmap_map_id\") or \"\"),\n"
            "            \"fullmap_map_json\": (self.key_config.get(\"fullmap_map_json\") or \"\"),\n"
            "            \"fullmap_data_dir\": (self.key_config.get(\"fullmap_data_dir\") or \"\"),",
        ),
        (
            "        else:\n"
            "            for p in (resource(\"..\", \"maps\", f\"{mid}.json\"),\n"
            "                      resource(\"maps\", f\"{mid}.json\"),\n"
            "                      r\"E:\\w11\\XUEXI\\mxdjson\\data\\maps\" + os.sep + f\"{mid}.json\"):\n"
            "                if p and os.path.isfile(p):\n"
            "                    target = p\n"
            "                    break",
            "        else:\n"
            "            for p in self._fullmap_map_json_candidates(mid, cfg):\n"
            "                if p and os.path.isfile(p):\n"
            "                    target = p\n"
            "                    break",
        ),
        (
            "            candidates = [\n"
            "                resource(\"..\", \"maps\", f\"{mid}.json\"),          # outputs/maps/\n"
            "                resource(\"maps\", f\"{mid}.json\"),                # outputs/app/maps/\n"
            "                r\"E:\\w11\\XUEXI\\mxdjson\\data\\maps\" + os.sep + f\"{mid}.json\",\n"
            "            ]",
            "            candidates = self._fullmap_map_json_candidates(mid, cfg)",
        ),
        (
            "    # ---------------------- 地图搜索（全图巡路） ---------------------- #\n"
            "    def _load_map_lib(self) -> list:\n"
            "        \"\"\"加载地图名称库：[(map_id, 显示文本, 搜索键)]；失败返回 []。\"\"\"\n"
            "        if self._map_lib is not None:\n"
            "            return self._map_lib\n"
            "        lib = []\n"
            "        for path in MAP_LIB_JSON_CANDIDATES:",
            "    # ---------------------- 地图搜索（全图巡路） ---------------------- #\n"
            "    def _fullmap_map_json_candidates(self, mid: str, cfg: dict | None = None) -> list[str]:\n"
            "        base = str((cfg or self.key_config).get(\"fullmap_data_dir\") or \"\").strip()\n"
            "        cands: list[str] = []\n"
            "        if base:\n"
            "            cands.append(os.path.join(base, \"maps\", f\"{mid}.json\"))\n"
            "            cands.append(os.path.join(base, f\"{mid}.json\"))\n"
            "        cands.extend([\n"
            "            resource(\"..\", \"maps\", f\"{mid}.json\"),\n"
            "            resource(\"maps\", f\"{mid}.json\"),\n"
            "            r\"E:\\w11\\XUEXI\\mxdjson\\data\\maps\" + os.sep + f\"{mid}.json\",\n"
            "        ])\n"
            "        return cands\n"
            "\n"
            "    def _fullmap_lib_candidates(self) -> list[str]:\n"
            "        base = str(self.key_config.get(\"fullmap_data_dir\") or \"\").strip()\n"
            "        cands: list[str] = []\n"
            "        if base:\n"
            "            cands.append(os.path.join(base, \"client\", \"local_maps.json\"))\n"
            "            cands.append(os.path.join(base, \"local_maps.json\"))\n"
            "            cands.append(os.path.join(os.path.dirname(base), \"client\", \"local_maps.json\"))\n"
            "        cands.extend(MAP_LIB_JSON_CANDIDATES)\n"
            "        return cands\n"
            "\n"
            "    def _load_map_lib(self) -> list:\n"
            "        \"\"\"加载地图名称库：[(map_id, 显示文本, 搜索键)]；失败返回 []。\"\"\"\n"
            "        if self._map_lib is not None:\n"
            "            return self._map_lib\n"
            "        lib = []\n"
            "        for path in self._fullmap_lib_candidates():",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 5. app/main_window_capture.py: _collect_key_config 采集所有新增界面控件
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_capture.py", [
        (
            "            \"fullmap_map_id\": str(self.key_config.get(\"fullmap_map_id\") or \"\"),\n"
            "            \"fullmap_map_json\": str(self.key_config.get(\"fullmap_map_json\") or \"\"),",
            "            \"fullmap_map_id\": str(self.key_config.get(\"fullmap_map_id\") or \"\"),\n"
            "            \"fullmap_map_json\": str(self.key_config.get(\"fullmap_map_json\") or \"\"),\n"
            "            \"fullmap_data_dir\": (\n"
            "                self.fullmap_data_dir_edit.text().strip()\n"
            "                if hasattr(self, \"fullmap_data_dir_edit\")\n"
            "                else str(self.key_config.get(\"fullmap_data_dir\") or r\"E:\\w11\\XUEXI\\mxdjson\\data\")),\n"
            "            \"fullmap_combat_enabled\": (\n"
            "                bool(self.fullmap_combat_check.isChecked())\n"
            "                if hasattr(self, \"fullmap_combat_check\")\n"
            "                else bool(self.key_config.get(\"fullmap_combat_enabled\", True))),",
        ),
        (
            "            \"hud_mask_enabled\": bool(self.key_config.get(\"hud_mask_enabled\", True)),\n"
            "            \"hud_mask_bottom_px\": int(self.key_config.get(\"hud_mask_bottom_px\", 0) or 0),",
            "            \"hud_mask_enabled\": (\n"
            "                bool(self.hud_mask_check.isChecked())\n"
            "                if hasattr(self, \"hud_mask_check\")\n"
            "                else bool(self.key_config.get(\"hud_mask_enabled\", True))),\n"
            "            \"hud_mask_bottom_px\": (\n"
            "                int(self.hud_bottom_spin.value())\n"
            "                if hasattr(self, \"hud_bottom_spin\")\n"
            "                else int(self.key_config.get(\"hud_mask_bottom_px\", 0) or 0)),\n"
            "            \"realme_zoom_enabled\": (\n"
            "                bool(self.realme_zoom_check.isChecked())\n"
            "                if hasattr(self, \"realme_zoom_check\")\n"
            "                else bool(self.key_config.get(\"realme_zoom_enabled\", True))),\n"
            "            \"realme_still_stop_s\": (\n"
            "                float(self.still_stop_spin.value())\n"
            "                if hasattr(self, \"still_stop_spin\")\n"
            "                else float(self.key_config.get(\"realme_still_stop_s\", 120.0))),\n"
            "            \"attack_mouse_enabled\": (\n"
            "                bool(self.attack_mouse_check.isChecked())\n"
            "                if hasattr(self, \"attack_mouse_check\")\n"
            "                else bool(self.key_config.get(\"attack_mouse_enabled\", True))),\n"
            "            \"normal_enable\": (\n"
            "                not bool(self.only_jc_mode_check.isChecked())\n"
            "                if hasattr(self, \"only_jc_mode_check\")\n"
            "                else bool(self.key_config.get(\"normal_enable\", True))),\n"
            "            \"jc_alert_enabled\": (\n"
            "                bool(self.jc_alert_check.isChecked())\n"
            "                if hasattr(self, \"jc_alert_check\")\n"
            "                else bool(self.key_config.get(\"jc_alert_enabled\", True))),\n"
            "            \"jc_result_esc_enabled\": (\n"
            "                bool(self.jc_esc_check.isChecked())\n"
            "                if hasattr(self, \"jc_esc_check\")\n"
            "                else bool(self.key_config.get(\"jc_result_esc_enabled\", True))),",
        ),
        (
            "            \"human_burst_enabled\": (\n"
            "                bool(self.human_burst_check.isChecked())\n"
            "                if hasattr(self, \"human_burst_check\")\n"
            "                else bool(self.key_config.get(\"human_burst_enabled\", False))),",
            "            \"human_burst_enabled\": (\n"
            "                bool(self.human_burst_check.isChecked())\n"
            "                if hasattr(self, \"human_burst_check\")\n"
            "                else bool(self.key_config.get(\"human_burst_enabled\", False))),\n"
            "            \"bridge_esc_enabled\": (\n"
            "                bool(self.jc_esc_check.isChecked())\n"
            "                if hasattr(self, \"jc_esc_check\")\n"
            "                else bool(self.key_config.get(\"bridge_esc_enabled\", True))),",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 6. examples/demo_follow_me_config.py: 脚本读取 Batch 4 新增配置
    # ------------------------------------------------------------------ #
    changed += int(patch_file("examples/demo_follow_me_config.py", [
        (
            "    _jdir = str(data.get(\"jc_rec_dir\") or \"\").strip()\n"
            "    if _jdir:\n"
            "        CONFIG[\"jc_rec_dir\"] = _jdir",
            "    _jdir = str(data.get(\"jc_rec_dir\") or \"\").strip()\n"
            "    if _jdir:\n"
            "        CONFIG[\"jc_rec_dir\"] = _jdir\n"
            "    _fdir = str(data.get(\"fullmap_data_dir\") or \"\").strip()\n"
            "    if _fdir:\n"
            "        CONFIG[\"fullmap_data_dir\"] = _fdir\n"
            "    _fjson = str(data.get(\"fullmap_map_json\") or \"\").strip()\n"
            "    if _fjson:\n"
            "        CONFIG[\"fullmap_map_json\"] = _fjson\n"
            "    if \"realme_still_stop_s\" in data:\n"
            "        try:\n"
            "            CONFIG[\"realme_still_stop_s\"] = max(0.0, min(86400.0, float(data.get(\"realme_still_stop_s\"))))\n"
            "        except (TypeError, ValueError):\n"
            "            pass\n"
            "    for _b4f in (\"fullmap_combat_enabled\", \"attack_mouse_enabled\",\n"
            "                 \"normal_enable\", \"jc_alert_enabled\", \"jc_result_esc_enabled\"):\n"
            "        if _b4f in data:\n"
            "            _b4v = data.get(_b4f)\n"
            "            if isinstance(_b4v, str):\n"
            "                _b4v = _b4v.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "            CONFIG[_b4f] = bool(_b4v)",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 7. examples/demo_follow_me_minimap.py: _fullmap_get_graph 去除硬编码路径
    # ------------------------------------------------------------------ #
    changed += int(patch_file("examples/demo_follow_me_minimap.py", [
        (
            "        path = os.path.join(r\"E:\\w11\\XUEXI\\mxdjson\\data\\maps\", mid + \".json\")\n"
            "        if os.path.isfile(path):",
            "        cands = []\n"
            "        _explicit = str(CONFIG.get(\"fullmap_map_json\") or \"\").strip()\n"
            "        if _explicit:\n"
            "            cands.append(_explicit)\n"
            "        _base = str(CONFIG.get(\"fullmap_data_dir\") or \"\").strip()\n"
            "        if _base:\n"
            "            cands.append(os.path.join(_base, \"maps\", mid + \".json\"))\n"
            "            cands.append(os.path.join(_base, mid + \".json\"))\n"
            "        cands.append(os.path.join(r\"E:\\w11\\XUEXI\\mxdjson\\data\\maps\", mid + \".json\"))\n"
            "        path = next((p for p in cands if p and os.path.isfile(p)), cands[0])\n"
            "        if os.path.isfile(path):",
        ),
    ]))

    return changed


def run_verify() -> None:
    print("[VERIFY] Running examples/fullmap_motion.py ...")
    subprocess.run([sys.executable, str(ROOT / "examples" / "fullmap_motion.py")], check=True)

    sys.path.insert(0, str(ROOT))
    from app import key_config
    c = key_config._coerce({
        "fullmap_data_dir": r"D:\\maps_data",
        "fullmap_combat_enabled": False,
        "hud_mask_enabled": False,
        "hud_mask_bottom_px": 80,
        "realme_zoom_enabled": False,
        "realme_still_stop_s": 0,
        "attack_mouse_enabled": False,
        "normal_enable": False,
        "jc_alert_enabled": False,
        "jc_result_esc_enabled": False,
    })
    assert c["fullmap_data_dir"] == r"D:\\maps_data"
    assert c["fullmap_combat_enabled"] is False
    assert c["hud_mask_enabled"] is False
    assert c["hud_mask_bottom_px"] == 80
    assert c["realme_zoom_enabled"] is False
    assert c["realme_still_stop_s"] == 0.0
    assert c["attack_mouse_enabled"] is False
    assert c["normal_enable"] is False
    assert c["jc_alert_enabled"] is False
    assert c["jc_result_esc_enabled"] is False

    ui_src = (ROOT / "app" / "main_window_ui.py").read_text(encoding="utf-8")
    for name in ("hud_mask_check", "hud_bottom_spin", "realme_zoom_check",
                 "fullmap_data_dir_edit", "fullmap_combat_check",
                 "attack_mouse_check", "still_stop_spin",
                 "only_jc_mode_check", "jc_alert_check", "jc_esc_check"):
        assert name in ui_src, f"missing widget {name}"

    mm_src = (ROOT / "examples" / "demo_follow_me_minimap.py").read_text(encoding="utf-8")
    assert "fullmap_data_dir" in mm_src

    print("[PASS] Batch 4 map dir & high-frequency GUI config assertions passed.")


def main() -> None:
    print(f"[ROOT] {ROOT}")
    changed = apply_all()
    print(f"DONE: 7 files checked & compiled ({changed} updated).")
    if "--verify" in sys.argv:
        run_verify()


if __name__ == "__main__":
    main()
