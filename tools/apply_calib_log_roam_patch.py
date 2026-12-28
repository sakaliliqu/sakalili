#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""套用四項調整（含審計修正、自動驗證與可選一鍵推送 GitHub）：
1. 停止日常掛機持續追加 fullmap_calib.csv / fullmap_air_calib.csv（改由 fullmap_calib_record / fullmap_calib_walk 控制，並加 20MB 安全上限）。
2. 關閉 FULLMAP_SCROLL_CAPTURE（False），避免 outputs/fullmap_scroll_seq 持續存大量小地圖截圖。
3. 精簡主介面與腳本日誌（隱藏全圖畫布/參考/預覽統計/FPS/DEBUG 等刷屏日誌，主介面新增「详细日志」勾選框，並使用執行緒安全的純布林快取）。
4. 全圖巡路順路往平台空間較大一側多走半段的概率從 25% 提升為 75%。

用法（放在 outputs/ 或 outputs/tools/ 皆可自動辨識專案根目錄）：
  python apply_calib_log_roam_patch.py --verify
  python tools/apply_calib_log_roam_patch.py --verify --push --token <你的GitHub_PAT>
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import py_compile
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path


def _detect_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here, here.parent, Path.cwd()):
        if ((cand / "app" / "key_config.py").is_file()
                and (cand / "examples" / "fullmap_locator.py").is_file()):
            return cand
    return here.parent


ROOT = _detect_root()

PATCHED_FILES = [
    "app/main_window_shared.py",
    "app/main_window.py",
    "examples/fullmap_locator.py",
    "examples/demo_follow_me_core.py",
    "examples/demo_follow_me_config.py",
    "examples/demo_follow_me_patrol.py",
    "examples/demo_follow_me_main.py",
    "examples/demo_follow_me_combat_ext1.py",
    "app/key_config.py",
    "app/main_window_ui.py",
    "app/main_window_io.py",
    "app/main_window_script.py",
    "app/main_window_minimap.py",
    "app/main_window_capture.py",
]


def patch_file(rel: str, replacements: list[tuple[str, str]]) -> bool:
    path = ROOT / rel
    if not path.is_file():
        raise FileNotFoundError(
            f"找不到目標檔案：{path}（請在 outputs/ 目錄執行，或將此腳本放在 outputs/ 或 outputs/tools/ 下）")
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
    status = "UPDATED" if changed else "ALREADY_OK"
    print(f"[{status}] {rel}")
    return changed


def run_verify() -> None:
    print("[VERIFY] Running examples/fullmap_motion.py ...")
    subprocess.run([sys.executable, str(ROOT / "examples" / "fullmap_motion.py")], check=True)
    sys.path.insert(0, str(ROOT))
    from app.key_config import _coerce
    cfg = _coerce({})
    assert cfg["fullmap_roam_prob"] == 0.75, cfg["fullmap_roam_prob"]
    assert cfg["ui_verbose_log"] is False, cfg["ui_verbose_log"]
    assert _coerce({"ui_verbose_log": "true"})["ui_verbose_log"] is True
    assert _coerce({"fullmap_roam_prob": float("nan")})["fullmap_roam_prob"] == 0.75
    shared_src = (ROOT / "app" / "main_window_shared.py").read_text(encoding="utf-8")
    assert re.search(r"^FULLMAP_SCROLL_CAPTURE\s*=\s*False\b", shared_src, re.M), "FULLMAP_SCROLL_CAPTURE not False"
    sys.path.insert(0, str(ROOT / "examples"))
    import fullmap_locator as fl
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "c.csv")
        loc = fl.ShadowLocator({"fullmap_calib_max_bytes": 120}, csv_path=p)
        loc.update(10.0, 10.0, 1, now=1.0)
        loc.update(11.0, 10.0, 1, now=1.1)
        loc.update(12.0, 10.0, 1, now=1.2)
        sz1 = os.path.getsize(p)
        loc.update(13.0, 10.0, 1, now=1.3)
        loc.update(14.0, 10.0, 1, now=1.4)
        assert os.path.getsize(p) == sz1 and loc._csv_capped is True
        loc_none = fl.ShadowLocator({}, csv_path=None)
        loc_none.update(10.0, 10.0, 1, now=1.0)
        assert loc_none.x == 10.0
    print("[PASS] All targeted assertions passed.")


def _gh_api(method: str, url: str, token: str, payload: dict | None = None) -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "apply-calib-log-roam-patch",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API {method} {url} -> HTTP {exc.code}: {body}") from exc


def push_to_github(owner: str, repo: str, branch: str, token: str) -> None:
    if not token:
        raise RuntimeError("缺少 GitHub Token：請透過 --token <PAT> 或環境變數 GITHUB_TOKEN 提供")
    base_api = f"https://api.github.com/repos/{owner}/{repo}"
    ref = _gh_api("GET", f"{base_api}/git/ref/heads/{branch}", token)
    parent_sha = ref["object"]["sha"]
    commit = _gh_api("GET", f"{base_api}/git/commits/{parent_sha}", token)
    base_tree_sha = commit["tree"]["sha"]
    tree_entries = []
    for rel in PATCHED_FILES:
        raw = (ROOT / rel).read_bytes()
        blob = _gh_api("POST", f"{base_api}/git/blobs", token, {
            "content": base64.b64encode(raw).decode("ascii"),
            "encoding": "base64",
        })
        tree_entries.append({
            "path": rel,
            "mode": "100644",
            "type": "blob",
            "sha": blob["sha"],
        })
    new_tree = _gh_api("POST", f"{base_api}/git/trees", token, {
        "base_tree": base_tree_sha,
        "tree": tree_entries,
    })
    new_commit = _gh_api("POST", f"{base_api}/git/commits", token, {
        "message": "feat: disable scroll capture & daily calib csv, add concise log toggle, set roam_prob=0.75",
        "tree": new_tree["sha"],
        "parents": [parent_sha],
    })
    _gh_api("PATCH", f"{base_api}/git/refs/heads/{branch}", token, {
        "sha": new_commit["sha"],
        "force": False,
    })
    print(f"[PUSHED] {owner}/{repo}@{branch} -> {new_commit['sha']}")
    print(f"         https://github.com/{owner}/{repo}/commit/{new_commit['sha']}")


def apply_all() -> int:
    changed = 0

    # 1. app/main_window_shared.py: 關閉卷軸離線截圖採集
    changed += int(patch_file("app/main_window_shared.py", [
        (
            "FULLMAP_SCROLL_CAPTURE = True    # 卷轴自拼接采集开关：采够素材后改 False",
            "FULLMAP_SCROLL_CAPTURE = False   # 卷轴自拼接采集开关：日常挂机默认关闭，避免 outputs/fullmap_scroll_seq 持续存图",
        ),
    ]))

    # 2. app/main_window.py: 初始化跨執行緒安全布林屬性 _ui_verbose_log
    changed += int(patch_file("app/main_window.py", [
        (
            "        self.key_config = load_key_config()\n"
            "        self.platform_center = dict(self.key_config.get(\"platform_center\") or {})",
            "        self.key_config = load_key_config()\n"
            "        # 跨线程安全布尔缓存：供 _log_verbose 在后台线程读取，不直接访问 Qt 控件\n"
            "        self._ui_verbose_log = bool(self.key_config.get(\"ui_verbose_log\", False))\n"
            "        self.platform_center = dict(self.key_config.get(\"platform_center\") or {})",
        ),
    ]))

    # 3. examples/fullmap_locator.py: CSV 檔案大小上限保護（20MB）
    changed += int(patch_file("examples/fullmap_locator.py", [
        (
            "        self.csv_path = csv_path\n"
            "        self._csv_ready = False",
            "        self.csv_path = csv_path\n"
            "        self._csv_ready = False\n"
            "        # 标定 CSV 安全体积上限（默认 20MB，0=不限），防止开启采样后忘记关闭撑爆磁盘\n"
            "        try:\n"
            "            self.max_csv_bytes = max(\n"
            "                0, int(cfg.get(\"fullmap_calib_max_bytes\", 20 * 1024 * 1024) or 0))\n"
            "        except (TypeError, ValueError):\n"
            "            self.max_csv_bytes = 20 * 1024 * 1024\n"
            "        self._csv_capped = False\n"
            "        self._air_csv_capped = False",
        ),
        (
            "        if not self.csv_path:\n"
            "            return\n"
            "        if now - self._last_csv_at < 0.04:      # 最多 25Hz，避免写盘过密\n"
            "            return",
            "        if not self.csv_path or self._csv_capped:\n"
            "            return\n"
            "        if now - self._last_csv_at < 0.04:      # 最多 25Hz，避免写盘过密\n"
            "            return\n"
            "        if self.max_csv_bytes > 0:\n"
            "            try:\n"
            "                if (os.path.exists(self.csv_path)\n"
            "                        and os.path.getsize(self.csv_path) >= self.max_csv_bytes):\n"
            "                    self._csv_capped = True\n"
            "                    return\n"
            "            except OSError:\n"
            "                pass",
        ),
    ]))

    # 4. examples/demo_follow_me_core.py: 75% 順路多走 + 關閉日常標定 CSV 追加 + 預設精簡日誌開關
    changed += int(patch_file("examples/demo_follow_me_core.py", [
        (
            "    \"fullmap_roam_prob\": 0.25,           # 到台后偶尔顺路在当前平台多走半段路的概率（0=关闭）",
            "    \"fullmap_roam_prob\": 0.75,           # 到台后顺路往平台空间较大一侧多走半段路的概率（75%，0=关闭）",
        ),
        (
            "    \"fullmap_calib_csv\": \"fullmap_calib.csv\",  # 标定采样文件（相对 outputs/）",
            "    \"fullmap_calib_csv\": \"fullmap_calib.csv\",  # 标定采样文件（相对 outputs/）\n"
            "    # 日常挂机默认不持续追加写盘 fullmap_calib.csv / fullmap_air_calib.csv，\n"
            "    # 避免长时间运行文件无限增长；开启 fullmap_calib_walk 或手动改 True 时才落盘。\n"
            "    \"fullmap_calib_record\": False,\n"
            "    \"fullmap_calib_max_bytes\": 20 * 1024 * 1024,\n"
            "    \"fullmap_verbose_log\": False,",
        ),
    ]))

    # 5. examples/demo_follow_me_config.py: 同步 ui_verbose_log、精簡 _fullmap_log、降級刷屏日誌
    changed += int(patch_file("examples/demo_follow_me_config.py", [
        (
            "    if \"fullmap_roam_prob\" in data:\n"
            "        try:\n"
            "            CONFIG[\"fullmap_roam_prob\"] = min(\n"
            "                1.0, max(0.0, float(data.get(\"fullmap_roam_prob\"))))\n"
            "        except (TypeError, ValueError):\n"
            "            pass",
            "    if \"fullmap_roam_prob\" in data:\n"
            "        try:\n"
            "            CONFIG[\"fullmap_roam_prob\"] = min(\n"
            "                1.0, max(0.0, float(data.get(\"fullmap_roam_prob\"))))\n"
            "        except (TypeError, ValueError):\n"
            "            pass\n"
            "    if \"ui_verbose_log\" in data:\n"
            "        _v = data.get(\"ui_verbose_log\")\n"
            "        if isinstance(_v, str):\n"
            "            _v = _v.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "        _v = bool(_v)\n"
            "        CONFIG[\"fullmap_verbose_log\"] = _v\n"
            "        CONFIG[\"log_verbose\"] = _v\n"
            "    if \"fullmap_verbose_log\" in data:\n"
            "        _v = data.get(\"fullmap_verbose_log\")\n"
            "        if isinstance(_v, str):\n"
            "            _v = _v.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "        CONFIG[\"fullmap_verbose_log\"] = bool(_v)\n"
            "    if \"fullmap_calib_record\" in data:\n"
            "        _v = data.get(\"fullmap_calib_record\")\n"
            "        if isinstance(_v, str):\n"
            "            _v = _v.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "        CONFIG[\"fullmap_calib_record\"] = bool(_v)",
        ),
        (
            "    log(f\"[UM 鼠标] 时延（UM 帧到达→串口发出）{period:g}s：n={n} \"\n"
            "        f\"均值={avg:.1f}ms 最大={float(state.get('um_mouse_lat_max') or 0.0):.1f}ms\"\n"
            "        \"（只消费最新帧，不排队）\")",
            "    _diag(f\"[UM 鼠标] 时延（UM 帧到达→串口发出）{period:g}s：n={n} \"\n"
            "          f\"均值={avg:.1f}ms 最大={float(state.get('um_mouse_lat_max') or 0.0):.1f}ms\"\n"
            "          \"（只消费最新帧，不排队）\")",
        ),
        (
            "        if not _HST[\"cfg_logged\"]:\n"
            "            _HST[\"cfg_logged\"] = True\n"
            "            log(_human_summary_text())",
            "        if not _HST[\"cfg_logged\"]:\n"
            "            _HST[\"cfg_logged\"] = True\n"
            "            _diag(_human_summary_text())",
        ),
        (
            "def _fullmap_log(msg: str) -> None:\n"
            "    \"\"\"全图巡路分级日志：默认过滤高频子步调试日志（· [ / [全图·阶段] / [P9·状态]），\n"
            "    保留到达、闭环校验、战斗接管、恢复、告警与异常；设 fullmap_verbose_log=True 可全量输出。\"\"\"\n"
            "    if not msg:\n"
            "        return\n"
            "    if not bool(CONFIG.get(\"fullmap_verbose_log\", False)):\n"
            "        s = str(msg)\n"
            "        if (s.startswith(\"· [\")\n"
            "                or s.startswith(\"[全图·阶段] \")\n"
            "                or s.startswith(\"[P9·状态] \")):\n"
            "            return\n"
            "    log(msg)",
            "def _fullmap_log(msg: str) -> None:\n"
            "    \"\"\"全图巡路分级日志：默认只保留关键信息（告警/异常/失败/三级恢复/闭环/遍历完成），\n"
            "    过滤常规巡路刷屏明细；界面勾选「详细日志」或设 fullmap_verbose_log=True 时全量输出。\"\"\"\n"
            "    if not msg:\n"
            "        return\n"
            "    if not bool(CONFIG.get(\"fullmap_verbose_log\", False)):\n"
            "        s = str(msg)\n"
            "        if (s.startswith(\"· [\")\n"
            "                or s.startswith(\"[全图·阶段] \")\n"
            "                or s.startswith(\"[P9·状态] \")\n"
            "                or s.startswith(\"▶ 执行 \")\n"
            "                or s.startswith(\"[全图·路径] \")\n"
            "                or s.startswith(\"[全图·巡路] ✔ 到达 \")\n"
            "                or s.startswith(\"⚔️ [攻击优先中断]\")\n"
            "                or s.startswith(\"[全图·恢复] 第一级\")\n"
            "                or s.startswith(\"[全图·恢复] 第二级\")):\n"
            "            return\n"
            "    log(msg)",
        ),
    ]))

    # 6. examples/demo_follow_me_patrol.py: 75% 兜底 + 預設不寫標定 CSV + 空中標定大小上限 + 降級啟動提示
    changed += int(patch_file("examples/demo_follow_me_patrol.py", [
        (
            "    base = getattr(lx, \"csv_path\", None) or \"\"\n"
            "    if not base:\n"
            "        return\n"
            "    path = os.path.join(os.path.dirname(os.path.abspath(base)),\n"
            "                        \"fullmap_air_calib.csv\")",
            "    base = getattr(lx, \"csv_path\", None) or \"\"\n"
            "    if not base or getattr(lx, \"_air_csv_capped\", False):\n"
            "        return\n"
            "    path = os.path.join(os.path.dirname(os.path.abspath(base)),\n"
            "                        \"fullmap_air_calib.csv\")\n"
            "    max_bytes = int(getattr(lx, \"max_csv_bytes\", 20 * 1024 * 1024) or 0)\n"
            "    if max_bytes > 0:\n"
            "        try:\n"
            "            if os.path.exists(path) and os.path.getsize(path) >= max_bytes:\n"
            "                lx._air_csv_capped = True\n"
            "                return\n"
            "        except OSError:\n"
            "            pass",
        ),
        (
            "            roam_prob=float(CONFIG.get(\"fullmap_roam_prob\", 0.25)),",
            "            roam_prob=float(CONFIG.get(\"fullmap_roam_prob\", 0.75)),",
        ),
        (
            "        log(\"[全图·五步] 黄点锁位 → 平台追踪 → 抓绳爬层 → 跳跃重算 → 特殊接管\")",
            "        _diag(\"[全图·五步] 黄点锁位 → 平台追踪 → 抓绳爬层 → 跳跃重算 → 特殊接管\")",
        ),
        (
            "        _log_once_platform(\n"
            "            \"fullmap_calib_skip\",\n"
            "            \"[全图·标定] 已跳过标定步（沿用已有标定数据 %s）\"\n"
            "            % (CONFIG.get(\"fullmap_calib_csv\") or \"-\"))",
            "        _diag(\"[全图·标定] 已跳过标定步（沿用已有标定数据 %s）\"\n"
            "              % (CONFIG.get(\"fullmap_calib_csv\") or \"-\"))",
        ),
        (
            "    if _FULLMAP_LOCATOR is None:\n"
            "        csv_path = None\n"
            "        name = str(CONFIG.get(\"fullmap_calib_csv\") or \"\").strip()\n"
            "        if name:\n"
            "            base = os.path.normpath(os.path.join(\n"
            "                os.path.dirname(os.path.abspath(__file__)), \"..\"))\n"
            "            csv_path = os.path.join(base, name)\n"
            "        _FULLMAP_LOCATOR = ShadowLocator(CONFIG, csv_path)",
            "    if _FULLMAP_LOCATOR is None:\n"
            "        csv_path = None\n"
            "        _calib_write = bool(\n"
            "            CONFIG.get(\"fullmap_calib_record\", False)\n"
            "            or CONFIG.get(\"fullmap_calib_walk\", False)\n"
            "        )\n"
            "        name = str(CONFIG.get(\"fullmap_calib_csv\") or \"\").strip()\n"
            "        if _calib_write and name:\n"
            "            base = os.path.normpath(os.path.join(\n"
            "                os.path.dirname(os.path.abspath(__file__)), \"..\"))\n"
            "            csv_path = os.path.join(base, name)\n"
            "        _FULLMAP_LOCATOR = ShadowLocator(CONFIG, csv_path)",
        ),
    ]))

    # 7. examples/demo_follow_me_main.py: 安全區每 2 秒診斷與未啟用提示改 _diag
    changed += int(patch_file("examples/demo_follow_me_main.py", [
        (
            "                elif mode not in (\"dual_layer\", \"multi_layer\"):\n"
            "                    log(f\"[安全区] 门控未启用：安全区仅双层/多层挂机生效（mode={mode}），不限制黄菱形位置\")\n"
            "                else:\n"
            "                    log(f\"[安全区] 门控未启用：safe_zones 为空或未传入（mode={mode}），不限制黄菱形位置\")",
            "                elif mode not in (\"dual_layer\", \"multi_layer\"):\n"
            "                    _diag(f\"[安全区] 门控未启用：安全区仅双层/多层挂机生效（mode={mode}），不限制黄菱形位置\")\n"
            "                else:\n"
            "                    _diag(f\"[安全区] 门控未启用：safe_zones 为空或未传入（mode={mode}），不限制黄菱形位置\")",
        ),
        (
            "                        log(f\"[安全区] 诊断：me_cx={me_cx:.1f} me_cy={me_cy:.1f} 安全区X范围=\"\n"
            "                            f\"{' '.join(zones_info)} padding=0 包含={'是' if contains else '否'}\")",
            "                        _diag(f\"[安全区] 诊断：me_cx={me_cx:.1f} me_cy={me_cy:.1f} 安全区X范围=\"\n"
            "                              f\"{' '.join(zones_info)} padding=0 包含={'是' if contains else '否'}\")",
        ),
    ]))

    # 8. examples/demo_follow_me_combat_ext1.py: 雙層掛機高頻診斷改 _diag
    changed += int(patch_file("examples/demo_follow_me_combat_ext1.py", [
        (
            "            log(f\"[双层挂机][诊断] 小地图实际 {_fps10:.1f} FPS\"\n"
            "                f\"（{state['dl_dbg_mm_frames']} 帧 / {now - _mm_t0:.1f}s）\")",
            "            _diag(f\"[双层挂机][诊断] 小地图实际 {_fps10:.1f} FPS\"\n"
            "                  f\"（{state['dl_dbg_mm_frames']} 帧 / {now - _mm_t0:.1f}s）\")",
        ),
        (
            "                log(f\"[双层挂机][诊断] 跳后帧\"\n"
            "                    f\" t={now - float(state.get('dl_dbg_jump_t0') or now):.2f}s\"\n"
            "                    f\" me=({me_cx:.1f},{me_cy:.1f}) rise={_rise_px:+.1f}px\"\n"
            "                    f\" rope_top={(_rm['top'] if _rm else -1):.1f}\"\n"
            "                    f\" rope_bot={(_rm['bot'] if _rm else -1):.1f}\"\n"
            "                    f\" latched={1 if state.get('dl_climb_latched') else 0}\"\n"
            "                    f\" phase={state.get('dl_phase')}\")",
            "                _diag(f\"[双层挂机][诊断] 跳后帧\"\n"
            "                      f\" t={now - float(state.get('dl_dbg_jump_t0') or now):.2f}s\"\n"
            "                      f\" me=({me_cx:.1f},{me_cy:.1f}) rise={_rise_px:+.1f}px\"\n"
            "                      f\" rope_top={(_rm['top'] if _rm else -1):.1f}\"\n"
            "                      f\" rope_bot={(_rm['bot'] if _rm else -1):.1f}\"\n"
            "                      f\" latched={1 if state.get('dl_climb_latched') else 0}\"\n"
            "                      f\" phase={state.get('dl_phase')}\")",
        ),
        (
            "            log(f\"[双层挂机] 抓绳诊断：region={rope_region} \"\n"
            "                f\"err={x_error:+.1f} x_ok={int(bool(_climb_x_ok))} \"\n"
            "                f\"anchor={int(bool(_anchor_ok))} \"\n"
            "                f\"me_cy={me_cy:.1f} from_y={_from_txt} rise={_rise_txt} \"\n"
            "                f\"rose={int(bool(grab_rose))} \"\n"
            "                f\"confirm={int(state.get('dl_climb_confirm') or 0)}/\"\n"
            "                f\"{confirm_frames} rose_n={int(state.get('dl_grab_rose_confirm') or 0)}/\"\n"
            "                f\"{grab_rose_need}\")",
            "            _diag(f\"[双层挂机] 抓绳诊断：region={rope_region} \"\n"
            "                  f\"err={x_error:+.1f} x_ok={int(bool(_climb_x_ok))} \"\n"
            "                  f\"anchor={int(bool(_anchor_ok))} \"\n"
            "                  f\"me_cy={me_cy:.1f} from_y={_from_txt} rise={_rise_txt} \"\n"
            "                  f\"rose={int(bool(grab_rose))} \"\n"
            "                  f\"confirm={int(state.get('dl_climb_confirm') or 0)}/\"\n"
            "                  f\"{confirm_frames} rose_n={int(state.get('dl_grab_rose_confirm') or 0)}/\"\n"
            "                  f\"{grab_rose_need}\")",
        ),
        (
            "            log(f\"[双层挂机][诊断] 爬绳中 me_cy={me_cy:.1f} latched=1 \"\n"
            "                f\"saw_mid={int(bool(state.get('dl_climb_saw_mid')))} \"\n"
            "                f\"姿态={state.get('realme_facing_model') or '无'} \"\n"
            "                f\"age={now - float(state.get('realme_facing_model_at') or 0.0):.2f}s \"\n"
            "                f\"mid_now={int(bool(_mid_now))}\")",
            "            _diag(f\"[双层挂机][诊断] 爬绳中 me_cy={me_cy:.1f} latched=1 \"\n"
            "                  f\"saw_mid={int(bool(state.get('dl_climb_saw_mid')))} \"\n"
            "                  f\"姿态={state.get('realme_facing_model') or '无'} \"\n"
            "                  f\"age={now - float(state.get('realme_facing_model_at') or 0.0):.2f}s \"\n"
            "                  f\"mid_now={int(bool(_mid_now))}\")",
        ),
    ]))

    # 9. app/key_config.py: 收錄 fullmap_roam_prob (0.75) 與 ui_verbose_log (False)
    changed += int(patch_file("app/key_config.py", [
        (
            "    \"fullmap_dwell_stay_prob\": 0.30,               # 原地驻留概率（0~1；落点安全且去重不冲突时）\n"
            "    \"fullmap_interrupt_observe_s\": [0.0, 0.0],     # 攻击中断/战斗结束后的观察停顿（s）；2026-12-20 用户要求去掉 → (0,0) 不等",
            "    \"fullmap_dwell_stay_prob\": 0.30,               # 原地驻留概率（0~1；落点安全且去重不冲突时）\n"
            "    \"fullmap_roam_prob\": 0.75,                     # 顺路往平台空间较大一侧多走半段的概率（0~1）\n"
            "    \"fullmap_interrupt_observe_s\": [0.0, 0.0],     # 攻击中断/战斗结束后的观察停顿（s）；2026-12-20 用户要求去掉 → (0,0) 不等\n"
            "    \"ui_verbose_log\": False,                       # 详细日志开关：False=仅保留关键信息（隐藏全图画布/参考/预览等刷屏日志）",
        ),
        (
            "    \"fullmap_dwell_stay_prob\",\n"
            "    \"fullmap_interrupt_observe_s\",",
            "    \"fullmap_dwell_stay_prob\",\n"
            "    \"fullmap_roam_prob\",\n"
            "    \"fullmap_interrupt_observe_s\",",
        ),
        (
            "        \"fullmap_dwell_stay_prob\": float(DEFAULT_KEY_CONFIG[\"fullmap_dwell_stay_prob\"]),\n"
            "        \"fullmap_interrupt_observe_s\": list(DEFAULT_KEY_CONFIG[\"fullmap_interrupt_observe_s\"]),\n"
            "        \"combat_fence\": None,",
            "        \"fullmap_dwell_stay_prob\": float(DEFAULT_KEY_CONFIG[\"fullmap_dwell_stay_prob\"]),\n"
            "        \"fullmap_roam_prob\": float(DEFAULT_KEY_CONFIG[\"fullmap_roam_prob\"]),\n"
            "        \"fullmap_interrupt_observe_s\": list(DEFAULT_KEY_CONFIG[\"fullmap_interrupt_observe_s\"]),\n"
            "        \"ui_verbose_log\": bool(DEFAULT_KEY_CONFIG[\"ui_verbose_log\"]),\n"
            "        \"combat_fence\": None,",
        ),
        (
            "    try:\n"
            "        out[\"fullmap_dwell_stay_prob\"] = max(\n"
            "            0.0, min(1.0, float(data.get(\"fullmap_dwell_stay_prob\",\n"
            "                                        out[\"fullmap_dwell_stay_prob\"]))))\n"
            "    except (TypeError, ValueError):\n"
            "        pass",
            "    try:\n"
            "        out[\"fullmap_dwell_stay_prob\"] = max(\n"
            "            0.0, min(1.0, float(data.get(\"fullmap_dwell_stay_prob\",\n"
            "                                        out[\"fullmap_dwell_stay_prob\"]))))\n"
            "    except (TypeError, ValueError):\n"
            "        pass\n"
            "    out[\"fullmap_roam_prob\"] = _finite_float(\n"
            "        data.get(\"fullmap_roam_prob\", out[\"fullmap_roam_prob\"]),\n"
            "        out[\"fullmap_roam_prob\"], 0.0, 1.0)\n"
            "    _vlog = data.get(\"ui_verbose_log\", out[\"ui_verbose_log\"])\n"
            "    if isinstance(_vlog, str):\n"
            "        _vlog = _vlog.strip().lower() in (\"1\", \"true\", \"yes\", \"on\")\n"
            "    out[\"ui_verbose_log\"] = bool(_vlog)",
        ),
    ]))

    # 10. app/main_window_ui.py: 在日誌工具列加入「详细日志」勾選框（預設不勾）
    changed += int(patch_file("app/main_window_ui.py", [
        (
            "        log_bar.addWidget(self.log_filter_combo)\n"
            "        self.btn_clear_log = QPushButton(\"清除日志\")",
            "        log_bar.addWidget(self.log_filter_combo)\n"
            "        self.log_verbose_check = QCheckBox(\"详细日志\")\n"
            "        self.log_verbose_check.setChecked(\n"
            "            bool(self.key_config.get(\"ui_verbose_log\", False)))\n"
            "        self.log_verbose_check.setToolTip(\n"
            "            \"默认关闭：只保留关键信息、告警与异常，隐藏全图画布/参考/预览统计/FPS 等刷屏日志。\\n\"\n"
            "            \"有需要时勾选即可立即显示详细日志，并同步影响下次启动的脚本日志。\")\n"
            "        self.log_verbose_check.toggled.connect(self._on_log_verbose_toggled)\n"
            "        log_bar.addWidget(self.log_verbose_check)\n"
            "        self.btn_clear_log = QPushButton(\"清除日志\")",
        ),
    ]))

    # 11. app/main_window_io.py: 刷屏日誌過濾、跨執行緒安全的詳細日誌開關、DEBUG 啟動日誌降級
    changed += int(patch_file("app/main_window_io.py", [
        (
            "        dbg = lambda msg: self._log_script(f\"[DEBUG] {msg}\")",
            "        dbg = lambda msg: self._log_verbose(f\"[DEBUG] {msg}\")",
        ),
        (
            "    def _on_log_filter_changed(self, index: int) -> None:\n"
            "        \"\"\"切换「日志模块」下拉：清屏并按当前缓冲重放该模块的行。\"\"\"\n"
            "        name = str(self.log_filter_combo.currentText() or \"\")\n"
            "        self._log_module_filter = \"\" if index <= 0 or name == \"全部\" else name\n"
            "        try:\n"
            "            self.log_view.clear()\n"
            "        except Exception:\n"
            "            pass\n"
            "        for line in list(getattr(self, \"_log_buffer\", ())):\n"
            "            if not self._log_module_filter or self._log_module_of(line) == self._log_module_filter:\n"
            "                try:\n"
            "                    self.log_view.appendPlainText(line)\n"
            "                except Exception:\n"
            "                    pass\n"
            "\n"
            "    def _append_log(self, line: str) -> None:\n"
            "        if not hasattr(self, \"log_view\"):\n"
            "            return\n"
            "        mod = self._log_module_of(line)\n"
            "        try:\n"
            "            self._log_buffer.append(line)\n"
            "        except Exception:\n"
            "            pass\n"
            "        if not getattr(self, \"_log_module_filter\", \"\") or self._log_module_filter == mod:\n"
            "            try:\n"
            "                self.log_view.appendPlainText(line)\n"
            "            except Exception:\n"
            "                pass",
            "    def _is_verbose_log_enabled(self) -> bool:\n"
            "        \"\"\"跨线程安全读取详细日志开关：只读纯布尔属性，不直接访问 Qt 控件。\"\"\"\n"
            "        v = getattr(self, \"_ui_verbose_log\", None)\n"
            "        if v is not None:\n"
            "            return bool(v)\n"
            "        return bool(getattr(self, \"key_config\", {}).get(\"ui_verbose_log\", False))\n"
            "\n"
            "    @staticmethod\n"
            "    def _is_noisy_log_line(line: str) -> bool:\n"
            "        \"\"\"非关键/刷屏日志判定：未勾选「详细日志」时从界面隐藏。\"\"\"\n"
            "        s = str(line or \"\")\n"
            "        body = (s[9:] if len(s) >= 9 and s[2:3] == \":\" and s[5:6] == \":\" and s[8:9] == \" \"\n"
            "                else s)\n"
            "        noisy_prefixes = (\n"
            "            \"[全图·画布]\",\n"
            "            \"[全图·参考]\",\n"
            "            \"[全图·对齐]\",\n"
            "            \"[全图·采集]\",\n"
            "            \"[全图·影子]\",\n"
            "            \"[全图·对照]\",\n"
            "            \"[全图·阶段]\",\n"
            "            \"[全图·路径]\",\n"
            "            \"[P9·状态]\",\n"
            "            \"[预览]\",\n"
            "            \"[DEBUG]\",\n"
            "            \"[地图·插桩]\",\n"
            "            \"· [\",\n"
            "            \"▶ 执行 \",\n"
            "        )\n"
            "        if body.startswith(noisy_prefixes):\n"
            "            return True\n"
            "        if body.startswith(\"[识别] 实际 \") and \"推理跟不上\" not in body:\n"
            "            return True\n"
            "        return False\n"
            "\n"
            "    def _on_log_verbose_toggled(self, checked: bool) -> None:\n"
            "        \"\"\"切换「详细日志」开关：更新线程安全缓存、持久化并按新设置重放缓冲。\"\"\"\n"
            "        self._ui_verbose_log = bool(checked)\n"
            "        self.key_config[\"ui_verbose_log\"] = bool(checked)\n"
            "        try:\n"
            "            save_key_config(self._collect_key_config())\n"
            "        except Exception:\n"
            "            pass\n"
            "        self._replay_log_view()\n"
            "\n"
            "    def _replay_log_view(self) -> None:\n"
            "        if not hasattr(self, \"log_view\"):\n"
            "            return\n"
            "        verbose = self._is_verbose_log_enabled()\n"
            "        mod_filter = getattr(self, \"_log_module_filter\", \"\")\n"
            "        try:\n"
            "            self.log_view.clear()\n"
            "        except Exception:\n"
            "            pass\n"
            "        for line in list(getattr(self, \"_log_buffer\", ())):\n"
            "            if not verbose and self._is_noisy_log_line(line):\n"
            "                continue\n"
            "            if not mod_filter or self._log_module_of(line) == mod_filter:\n"
            "                try:\n"
            "                    self.log_view.appendPlainText(line)\n"
            "                except Exception:\n"
            "                    pass\n"
            "\n"
            "    def _on_log_filter_changed(self, index: int) -> None:\n"
            "        \"\"\"切换「日志模块」下拉：清屏并按当前缓冲重放该模块的行。\"\"\"\n"
            "        name = str(self.log_filter_combo.currentText() or \"\")\n"
            "        self._log_module_filter = \"\" if index <= 0 or name == \"全部\" else name\n"
            "        self._replay_log_view()\n"
            "\n"
            "    def _append_log(self, line: str) -> None:\n"
            "        if not hasattr(self, \"log_view\"):\n"
            "            return\n"
            "        mod = self._log_module_of(line)\n"
            "        try:\n"
            "            self._log_buffer.append(line)\n"
            "        except Exception:\n"
            "            pass\n"
            "        if self._is_verbose_log_enabled() or not self._is_noisy_log_line(line):\n"
            "            if not getattr(self, \"_log_module_filter\", \"\") or self._log_module_filter == mod:\n"
            "                try:\n"
            "                    self.log_view.appendPlainText(line)\n"
            "                except Exception:\n"
            "                    pass",
        ),
    ]))

    # 12. app/main_window_script.py: 新增 _log_verbose 並降級血藍數值刷屏
    changed += int(patch_file("app/main_window_script.py", [
        (
            "    def _log_script(self, text: str) -> None:\n"
            "        # 可能由脚本线程调用，统一通过信号切回 GUI 线程\n"
            "        self.bridge.log.emit(f\"{time.strftime('%H:%M:%S')} {text}\")",
            "    def _log_script(self, text: str) -> None:\n"
            "        # 可能由脚本线程调用，统一通过信号切回 GUI 线程\n"
            "        self.bridge.log.emit(f\"{time.strftime('%H:%M:%S')} {text}\")\n"
            "\n"
            "    def _log_verbose(self, text: str) -> None:\n"
            "        # 刷屏/调试日志：默认静默，勾选界面「详细日志」后才输出（跨线程安全）\n"
            "        if self._is_verbose_log_enabled():\n"
            "            self._log_script(text)",
        ),
        (
            "                if new_cur is not None and new_max is not None:\n"
            "                    self._log_script(\n"
            "                        f\"[吃药] {title} OCR：{new_cur}/{new_max} → \"\n"
            "                        f\"{new_pct:.0f}%（原文「{new.get('text')}」）\")\n"
            "                else:\n"
            "                    self._log_script(f\"[吃药] {title} 色条：{new_pct:.0f}%\")",
            "                if new_cur is not None and new_max is not None:\n"
            "                    self._log_verbose(\n"
            "                        f\"[吃药] {title} OCR：{new_cur}/{new_max} → \"\n"
            "                        f\"{new_pct:.0f}%（原文「{new.get('text')}」）\")\n"
            "                else:\n"
            "                    self._log_verbose(f\"[吃药] {title} 色条：{new_pct:.0f}%\")",
        ),
    ]))

    # 13. app/main_window_minimap.py: 靜默 [全图·画布]/[全图·参考]/[全图·对齐]/[全图·采集]/[地图·插桩]
    changed += int(patch_file("app/main_window_minimap.py", [
        (
            "                self._log_script(\n"
            "                    f\"[全图·参考] score={score:.3f} 双峰间隔=\"\n"
            "                    f\"{float(got.get('margin') or 0.0):.3f} \"\n"
            "                    f\"canvas=({lx:.1f},{ly:.1f})面板px\"\n"
            "                    f\"（参考图=({ref_x:.1f},{ref_y:.1f})\"\n"
            "                    f\"-原点({float(origin_x):.1f},{float(origin_y):.1f})）\")",
            "                self._log_verbose(\n"
            "                    f\"[全图·参考] score={score:.3f} 双峰间隔=\"\n"
            "                    f\"{float(got.get('margin') or 0.0):.3f} \"\n"
            "                    f\"canvas=({lx:.1f},{ly:.1f})面板px\"\n"
            "                    f\"（参考图=({ref_x:.1f},{ref_y:.1f})\"\n"
            "                    f\"-原点({float(origin_x):.1f},{float(origin_y):.1f})）\")",
        ),
        (
            "                if src == \"clamp\":\n"
            "                    self._log_script(\n"
            "                        f\"[全图·对齐] 贴边锚定 abs=\"\n"
            "                        f\"{float(res.get('abs') or 0.0):.1f}画布px\"\n"
            "                        f\" edge={int(res.get('edge') or 0):+d}\"\n"
            "                        f\" rel={float(res.get('offset', [0.0, 0.0])[0]):.1f}面板px\"\n"
            "                        f\" 黄点=({float(dot_local[0]):.1f},\"\n"
            "                        f\"{float(dot_local[1]):.1f})\")\n"
            "                else:\n"
            "                    self._log_script(\n"
            "                        f\"[全图·对齐] 锚点失效，回到相对滚动\"\n"
            "                        f\" rel={float(res.get('offset', [0.0, 0.0])[0]):.1f}面板px\"\n"
            "                        f\" 黄点=({float(dot_local[0]):.1f},\"\n"
            "                        f\"{float(dot_local[1]):.1f})\")",
            "                if src == \"clamp\":\n"
            "                    self._log_verbose(\n"
            "                        f\"[全图·对齐] 贴边锚定 abs=\"\n"
            "                        f\"{float(res.get('abs') or 0.0):.1f}画布px\"\n"
            "                        f\" edge={int(res.get('edge') or 0):+d}\"\n"
            "                        f\" rel={float(res.get('offset', [0.0, 0.0])[0]):.1f}面板px\"\n"
            "                        f\" 黄点=({float(dot_local[0]):.1f},\"\n"
            "                        f\"{float(dot_local[1]):.1f})\")\n"
            "                else:\n"
            "                    self._log_verbose(\n"
            "                        f\"[全图·对齐] 锚点失效，回到相对滚动\"\n"
            "                        f\" rel={float(res.get('offset', [0.0, 0.0])[0]):.1f}面板px\"\n"
            "                        f\" 黄点=({float(dot_local[0]):.1f},\"\n"
            "                        f\"{float(dot_local[1]):.1f})\")",
        ),
        (
            "                if line != getattr(self, \"_canvas_log_last\", None):\n"
            "                    self._canvas_log_last = line\n"
            "                    self._log_script(line)",
            "                if line != getattr(self, \"_canvas_log_last\", None):\n"
            "                    self._canvas_log_last = line\n"
            "                    self._log_verbose(line)",
        ),
        (
            "                self._log_script(f\"[全图·采集] 画布序列开始落盘：{out_dir}\")",
            "                self._log_verbose(f\"[全图·采集] 画布序列开始落盘：{out_dir}\")",
        ),
        (
            "            self._log_script(\n"
            "                f\"[地图·插桩] 搜索「{text}」无命中（词库 {len(lib)} 条，\"\n"
            "                f\"匹配键=街道+地图名小写子串）\")",
            "            self._log_verbose(\n"
            "                f\"[地图·插桩] 搜索「{text}」无命中（词库 {len(lib)} 条，\"\n"
            "                f\"匹配键=街道+地图名小写子串）\")",
        ),
        (
            "            self._log_script(\n"
            "                f\"[地图·插桩] 信号触发 index={combo.currentIndex()} \"\n"
            "                f\"data={combo.currentData()!r} text={combo.currentText()!r}\")",
            "            self._log_verbose(\n"
            "                f\"[地图·插桩] 信号触发 index={combo.currentIndex()} \"\n"
            "                f\"data={combo.currentData()!r} text={combo.currentText()!r}\")",
        ),
    ]))

    # 14. app/main_window_capture.py: 靜默 [预览] 與正常 FPS 刷屏，並持久化 ui_verbose_log
    changed += int(patch_file("app/main_window_capture.py", [
        (
            "            # 全图巡路驻留点拟人化（A+B）：同样透传，避免界面保存把外部改值重置\n"
            "            **{name: self.key_config.get(name, DEFAULT_KEY_CONFIG[name])\n"
            "               for name in FULLMAP_DWELL_CFG_FIELDS},\n"
            "        }",
            "            \"ui_verbose_log\": self._is_verbose_log_enabled(),\n"
            "            # 全图巡路驻留点拟人化（A+B）：同样透传，避免界面保存把外部改值重置\n"
            "            **{name: self.key_config.get(name, DEFAULT_KEY_CONFIG[name])\n"
            "               for name in FULLMAP_DWELL_CFG_FIELDS},\n"
            "        }",
        ),
        (
            "                    self._log_script(\n"
            "                        f\"[预览] realme 框贴住识别区域{side}边缘\"\n"
            "                        f\"（y1={y1:.0f}, y2={y2:.0f}, 区域高={rh:.0f}）；\"\n"
            "                        \"如频繁丢失请扩大识别区域\")",
            "                    self._log_verbose(\n"
            "                        f\"[预览] realme 框贴住识别区域{side}边缘\"\n"
            "                        f\"（y1={y1:.0f}, y2={y2:.0f}, 区域高={rh:.0f}）；\"\n"
            "                        \"如频繁丢失请扩大识别区域\")",
        ),
        (
            "                    self._log_script(\n"
            "                        f\"[预览] realme 本帧未检出，短时保持上一次框\"\n"
            "                        f\"（{int((now - last['t']) * 1000)}ms ≤ {hold_ms}ms）\")",
            "                    self._log_verbose(\n"
            "                        f\"[预览] realme 本帧未检出，短时保持上一次框\"\n"
            "                        f\"（{int((now - last['t']) * 1000)}ms ≤ {hold_ms}ms）\")",
        ),
        (
            "            self._log_script(\n"
            "                f\"[预览] realme 10s 统计：检出 {self._realme_seen}/{total}\"\n"
            "                f\"（{ratio:.0f}%），conf min/avg/max=\"\n"
            "                f\"{cmin:.2f}/{avg:.2f}/{cmax:.2f}，\"\n"
            "                f\"低置信(<0.35)={self._realme_low} 次，\"\n"
            "                f\"中心最大跳幅 dx={self._realme_jitter[0]:.1f}px \"\n"
            "                f\"dy={self._realme_jitter[1]:.1f}px，\"\n"
            "                f\"最大连续丢帧={self._realme_miss_max}，\"\n"
            "                f\"短时保持={self._realme_hold_n} 次（hold={hold_ms}ms）\")",
            "            self._log_verbose(\n"
            "                f\"[预览] realme 10s 统计：检出 {self._realme_seen}/{total}\"\n"
            "                f\"（{ratio:.0f}%），conf min/avg/max=\"\n"
            "                f\"{cmin:.2f}/{avg:.2f}/{cmax:.2f}，\"\n"
            "                f\"低置信(<0.35)={self._realme_low} 次，\"\n"
            "                f\"中心最大跳幅 dx={self._realme_jitter[0]:.1f}px \"\n"
            "                f\"dy={self._realme_jitter[1]:.1f}px，\"\n"
            "                f\"最大连续丢帧={self._realme_miss_max}，\"\n"
            "                f\"短时保持={self._realme_hold_n} 次（hold={hold_ms}ms）\")",
        ),
        (
            "        line = (f\"[识别] 实际 {actual:.1f} FPS（目标≥{cfg}，\"\n"
            "                f\"推理 {infer:.1f}ms）\")\n"
            "        if actual < cfg * 0.8:\n"
            "            line += \"，推理跟不上（瓶颈=GPU/模型）\"\n"
            "        self._log_script(line)",
            "        line = (f\"[识别] 实际 {actual:.1f} FPS（目标≥{cfg}，\"\n"
            "                f\"推理 {infer:.1f}ms）\")\n"
            "        if actual < cfg * 0.8:\n"
            "            self._log_script(line + \"，推理跟不上（瓶颈=GPU/模型）\")\n"
            "        else:\n"
            "            self._log_verbose(line)",
        ),
    ]))

    return changed


def main() -> None:
    parser = argparse.ArgumentParser(description="套用標定停寫、關閉卷軸截圖、精簡日誌與 75% 順路多走補丁")
    parser.add_argument("--verify", action="store_true", help="套用後執行 fullmap_motion 自檢與針對性斷言")
    parser.add_argument("--push", action="store_true", help="將修改後的 14 個檔案以單次原子提交推送至 GitHub")
    parser.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""), help="GitHub PAT（或設 GITHUB_TOKEN 環境變數）")
    parser.add_argument("--owner", default="sakaliliqu")
    parser.add_argument("--repo", default="sakalili")
    parser.add_argument("--branch", default="refactor/split-monoliths")
    args = parser.parse_args()

    print(f"[ROOT] {ROOT}")
    changed = apply_all()
    print(f"DONE: 14 files checked & compiled ({changed} updated).")
    if args.verify:
        run_verify()
    if args.push:
        push_to_github(args.owner, args.repo, args.branch, args.token)


if __name__ == "__main__":
    main()
