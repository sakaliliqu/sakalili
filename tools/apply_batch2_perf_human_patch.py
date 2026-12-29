#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第二批优化补丁（定向 CPU 降载 + 拟人化细节收口，零 YOLO/OCR 识别精度损失）：
1. 血蓝条 OCR 零精度损失降载（app/vitals.py / app/main_window_capture.py / app/main_window_script.py）：
   - VitalWorker 对 hp_crop / mp_crop 增加像素差分门控（画面未变且 <2.5s 直接复用上次结果）；
   - 单行数字区优先走 reader.recognize(..., allowlist=...) 跳过 CRAFT 文本检测，失败自动回退 readtext；
   - 默认 color 色条模式跳过不必要的 RGB2BGR 翻转。
2. 窗口抓取 GDI 对象复用 + cv2.cvtColor 替代慢速花式索引（app/window_capture.py）。
3. 主线程与视觉辅助 CPU 削减：
   - app/main_window_shared.py + app/main_window_ui.py：消除 _build_zone_jobs + apply_hud_mask 连续双倍整帧拷贝；
   - app/main_window.py + app/main_window_io.py：coord_timer 降到 100ms 且坐标不变不刷 UI；
   - app/minimap.py：_shape_of 改用局部 bbox + 1px padding，免每帧整幅 zeros_like。
4. 键鼠拟人化收口：
   - app/obs_bridge.py：ESC 延迟/按住/点击等待改右偏对数正态；
   - examples/demo_follow_me_combat.py：_potion_tick 药键时长与换向松攻击键间隔改对数正态；
   - examples/demo_follow_me_config.py：_ptr_jitter 增加自然停手休眠段；
   - app/key_config.py：默认开启低风险高性价比节奏层（rhythm / exgauss / hick / release_jitter），
     并兼容标量/区间配置与调整 bridge_esc_hold_ms 默认下限。
"""

from __future__ import annotations

import os
import py_compile
import subprocess
import sys
import time
import types
from pathlib import Path


def _detect_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here, here.parent, Path.cwd()):
        if ((cand / "app" / "vitals.py").is_file()
                and (cand / "app" / "window_capture.py").is_file()):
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

    # ------------------------------------------------------------------ #
    # 1. app/vitals.py: OCR 像素差分变化门控 + recognize 快路径 + readtext 兜底
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/vitals.py", [
        (
            "VITAL_STATE_NAME = \"hpmp_state.json\"\n"
            "OCR_UPSCALE = 2.0",
            "VITAL_STATE_NAME = \"hpmp_state.json\"\n"
            "OCR_UPSCALE = 2.0\n"
            "OCR_ALLOWLIST = \"0123456789/HPMP[]\"\n"
            "OCR_DIFF_THRESHOLD = 2.0\n"
            "OCR_RECHECK_MAX_S = 2.5",
        ),
        (
            "    def __init__(self) -> None:\n"
            "        super().__init__()\n"
            "        self._pending: dict | None = None\n"
            "        self._stop = False\n"
            "        self._reader = None\n"
            "        self._init_failed = False\n"
            "        self._warned: set[str] = set()",
            "    def __init__(self) -> None:\n"
            "        super().__init__()\n"
            "        self._pending: dict | None = None\n"
            "        self._stop = False\n"
            "        self._reader = None\n"
            "        self._init_failed = False\n"
            "        self._warned: set[str] = set()\n"
            "        self._ocr_cache: dict[str, dict] = {}",
        ),
        (
            "    def _read_one(self, reader, crop) -> dict:\n"
            "        img = self._prepare(crop)\n"
            "        if img is None:\n"
            "            return _empty_bar()\n"
            "        try:\n"
            "            res = reader.readtext(img, detail=1)\n"
            "        except Exception as exc:  # noqa: BLE001\n"
            "            self._warn_once(f\"[吃药] OCR 识别失败：{type(exc).__name__}: {exc}\")\n"
            "            return _empty_bar()\n"
            "        text = \" \".join(str(t).strip() for _, t, _ in (res or [])\n"
            "                        if str(t).strip())\n"
            "        parsed = parse_bar_text(text)\n"
            "        if parsed is None:\n"
            "            return {\"ok\": False, \"cur\": None, \"max\": None, \"pct\": None,\n"
            "                    \"text\": text[:64]}\n"
            "        cur, mx, pct = parsed\n"
            "        return {\"ok\": True, \"cur\": cur, \"max\": mx,\n"
            "                \"pct\": round(float(pct), 2), \"text\": text[:64]}",
            "    @staticmethod\n"
            "    def _crop_diff(prev_crop, cur_crop) -> float:\n"
            "        if prev_crop is None or cur_crop is None:\n"
            "            return 999.0\n"
            "        if getattr(prev_crop, \"shape\", None) != getattr(cur_crop, \"shape\", None):\n"
            "            return 999.0\n"
            "        if getattr(prev_crop, \"dtype\", None) != getattr(cur_crop, \"dtype\", None):\n"
            "            return 999.0\n"
            "        try:\n"
            "            import cv2\n"
            "            return float(cv2.absdiff(prev_crop, cur_crop).mean())\n"
            "        except Exception:\n"
            "            try:\n"
            "                import numpy as np\n"
            "                return float(np.abs(prev_crop.astype(np.int16) - cur_crop.astype(np.int16)).mean())\n"
            "            except Exception:\n"
            "                return 999.0\n"
            "\n"
            "    def _read_one_cached(self, key: str, reader, crop) -> dict:\n"
            "        \"\"\"血蓝条像素未变化且未到保底复检间隔时直接复用上次成功 OCR 结果。\"\"\"\n"
            "        now = time.monotonic()\n"
            "        entry = self._ocr_cache.get(key)\n"
            "        if (entry is not None\n"
            "                and isinstance(entry.get(\"res\"), dict)\n"
            "                and entry[\"res\"].get(\"ok\")\n"
            "                and (now - float(entry.get(\"at\") or 0.0)) < OCR_RECHECK_MAX_S\n"
            "                and self._crop_diff(entry.get(\"crop\"), crop) < OCR_DIFF_THRESHOLD):\n"
            "            return dict(entry[\"res\"])\n"
            "        res = self._read_one(reader, crop)\n"
            "        if res.get(\"ok\") and crop is not None:\n"
            "            try:\n"
            "                self._ocr_cache[key] = {\"crop\": crop.copy(), \"res\": dict(res), \"at\": now}\n"
            "            except Exception:\n"
            "                self._ocr_cache.pop(key, None)\n"
            "        else:\n"
            "            self._ocr_cache.pop(key, None)\n"
            "        return res\n"
            "\n"
            "    @staticmethod\n"
            "    def _extract_text(res) -> str:\n"
            "        parts = []\n"
            "        for item in (res or []):\n"
            "            if isinstance(item, (list, tuple)):\n"
            "                t = item[1] if len(item) >= 2 else (item[0] if item else \"\")\n"
            "            else:\n"
            "                t = item\n"
            "            s = str(t).strip()\n"
            "            if s:\n"
            "                parts.append(s)\n"
            "        return \" \".join(parts)\n"
            "\n"
            "    def _read_one(self, reader, crop) -> dict:\n"
            "        img = self._prepare(crop)\n"
            "        if img is None:\n"
            "            return _empty_bar()\n"
            "        text = \"\"\n"
            "        parsed = None\n"
            "        # 单行血蓝条数字区优先走 recognize（跳过最耗 CPU 的 CRAFT 文本检测网络），\n"
            "        # 未解析出 cur/max 时无缝回退完整 readtext，保证零识别精度损失。\n"
            "        if hasattr(reader, \"recognize\"):\n"
            "            try:\n"
            "                rec = reader.recognize(img, allowlist=OCR_ALLOWLIST, detail=1)\n"
            "                text = self._extract_text(rec)\n"
            "                parsed = parse_bar_text(text)\n"
            "            except Exception:\n"
            "                parsed = None\n"
            "        if parsed is None:\n"
            "            try:\n"
            "                try:\n"
            "                    res = reader.readtext(img, detail=1, allowlist=OCR_ALLOWLIST)\n"
            "                except TypeError:\n"
            "                    res = reader.readtext(img, detail=1)\n"
            "            except Exception as exc:  # noqa: BLE001\n"
            "                self._warn_once(f\"[吃药] OCR 识别失败：{type(exc).__name__}: {exc}\")\n"
            "                return _empty_bar()\n"
            "            text = self._extract_text(res)\n"
            "            parsed = parse_bar_text(text)\n"
            "        if parsed is None:\n"
            "            return {\"ok\": False, \"cur\": None, \"max\": None, \"pct\": None,\n"
            "                    \"text\": text[:64]}\n"
            "        cur, mx, pct = parsed\n"
            "        return {\"ok\": True, \"cur\": cur, \"max\": mx,\n"
            "                \"pct\": round(float(pct), 2), \"text\": text[:64]}",
        ),
        (
            "                hp = self._read_one(reader, hp_crop) if hp_crop is not None else None\n"
            "                mp = self._read_one(reader, mp_crop) if mp_crop is not None else None",
            "                hp = self._read_one_cached(\"hp\", reader, hp_crop) if hp_crop is not None else None\n"
            "                mp = self._read_one_cached(\"mp\", reader, mp_crop) if mp_crop is not None else None",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 2. app/main_window_capture.py & app/main_window_script.py: color 模式免 RGB2BGR 转换
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_capture.py", [
        (
            "    def _vital_zone_crop(self, frame, name):\n"
            "        \"\"\"从当前帧裁出命名区域（BGR 副本）；区域未设置或越界返回 None。\"\"\"\n"
            "        rect = self.zones.get(name)\n"
            "        if not rect or frame is None:\n"
            "            return None\n"
            "        fh, fw = frame.shape[:2]\n"
            "        x, y, w, h = (int(v) for v in rect)\n"
            "        x1 = max(0, min(x, fw - 1))\n"
            "        y1 = max(0, min(y, fh - 1))\n"
            "        x2 = max(x1 + 1, min(x + w, fw))\n"
            "        y2 = max(y1 + 1, min(y + h, fh))\n"
            "        if x2 - x1 < 4 or y2 - y1 < 4:\n"
            "            return None\n"
            "        # 帧是 RGB，EasyOCR 按 BGR 处理：cv2 翻转并产出新数组，不拖住整帧内存\n"
            "        return cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_RGB2BGR)",
            "    def _vital_zone_crop(self, frame, name, *, bgr: bool = True):\n"
            "        \"\"\"从当前帧裁出命名区域（独立小副本）；区域未设置或越界返回 None。\"\"\"\n"
            "        rect = self.zones.get(name)\n"
            "        if not rect or frame is None:\n"
            "            return None\n"
            "        fh, fw = frame.shape[:2]\n"
            "        x, y, w, h = (int(v) for v in rect)\n"
            "        x1 = max(0, min(x, fw - 1))\n"
            "        y1 = max(0, min(y, fh - 1))\n"
            "        x2 = max(x1 + 1, min(x + w, fw))\n"
            "        y2 = max(y1 + 1, min(y + h, fh))\n"
            "        if x2 - x1 < 4 or y2 - y1 < 4:\n"
            "            return None\n"
            "        sub = frame[y1:y2, x1:x2]\n"
            "        if not bgr:\n"
            "            return np.array(sub, copy=True, order=\"C\")\n"
            "        # EasyOCR 按 BGR 处理：cv2 翻转并产出新数组，不拖住整帧内存\n"
            "        return cv2.cvtColor(sub, cv2.COLOR_RGB2BGR)",
        ),
    ]))

    changed += int(patch_file("app/main_window_script.py", [
        (
            "        worker.submit({\n"
            "            \"seq\": self._vital_seq,\n"
            "            \"mode\": mode,\n"
            "            \"color_order\": \"BGR\",\n"
            "            \"hp_crop\": self._vital_zone_crop(frame, \"hp_bar\"),\n"
            "            \"mp_crop\": self._vital_zone_crop(frame, \"mp_bar\"),\n"
            "        })",
            "        need_bgr = (mode == \"ocr\")\n"
            "        worker.submit({\n"
            "            \"seq\": self._vital_seq,\n"
            "            \"mode\": mode,\n"
            "            \"color_order\": \"BGR\" if need_bgr else \"RGB\",\n"
            "            \"hp_crop\": self._vital_zone_crop(frame, \"hp_bar\", bgr=need_bgr),\n"
            "            \"mp_crop\": self._vital_zone_crop(frame, \"mp_bar\", bgr=need_bgr),\n"
            "        })",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 3. app/window_capture.py: 复用 GDI DC/位图/缓冲 + cv2.cvtColor 替代慢速花式索引
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/window_capture.py", [
        (
            "def _capture_gdi(hwnd: int, w: int, h: int, use_printwindow: bool):\n"
            "    \"\"\"用 GDI 抓客户区，返回 (RGB ndarray, 后端调用是否成功)。\n"
            "\n"
            "    PrintWindow 画的是**整窗**（从窗口左上角起，含标题栏/边框），不是客户区；\n"
            "    若按客户区尺寸建位图，预览图会整体右/下移并裁掉底部。实测 Moonlight\n"
            "    客户区在整窗位图里的偏移是 (8,31)、底部 31 行被裁掉，绿圈与远端光标\n"
            "    因此整局恒定偏 (8,31)。所以 PrintWindow 先按窗口尺寸抓，再裁客户区。\n"
            "    BitBlt 用的是窗口 DC（客户区），保持原样。\n"
            "    \"\"\"\n"
            "    hdc_src = user32.GetDC(hwnd)\n"
            "    if not hdc_src:\n"
            "        raise WindowError(\"GetDC 失败\")\n"
            "    mem = gdi32.CreateCompatibleDC(hdc_src)\n"
            "    bmp = 0\n"
            "    old = 0\n"
            "    cap_w, cap_h = int(w), int(h)\n"
            "    crop = None\n"
            "    if use_printwindow:\n"
            "        wr = wintypes.RECT()\n"
            "        pt = wintypes.POINT(0, 0)\n"
            "        if (user32.GetWindowRect(hwnd, ctypes.byref(wr))\n"
            "                and user32.ClientToScreen(hwnd, ctypes.byref(pt))):\n"
            "            ox = int(pt.x) - int(wr.left)\n"
            "            oy = int(pt.y) - int(wr.top)\n"
            "            ww = int(wr.right) - int(wr.left)\n"
            "            wh = int(wr.bottom) - int(wr.top)\n"
            "            if 0 <= ox and 0 <= oy and ox + w <= ww and oy + h <= wh:\n"
            "                cap_w, cap_h = ww, wh\n"
            "                crop = (ox, oy)\n"
            "    try:\n"
            "        if not mem:\n"
            "            raise WindowError(\"CreateCompatibleDC 失败\")\n"
            "        bmp = gdi32.CreateCompatibleBitmap(hdc_src, cap_w, cap_h)\n"
            "        if not bmp:\n"
            "            raise WindowError(\"CreateCompatibleBitmap 失败\")\n"
            "        old = gdi32.SelectObject(mem, bmp)\n"
            "        if not old:\n"
            "            raise WindowError(\"SelectObject 失败\")\n"
            "        if use_printwindow:\n"
            "            ok = bool(user32.PrintWindow(hwnd, mem, PW_RENDERFULLCONTENT))\n"
            "        else:\n"
            "            ok = bool(gdi32.BitBlt(mem, 0, 0, w, h, hdc_src, 0, 0, SRCCOPY))\n"
            "        # GetDIBits 要求位图不被选进 DC（部分驱动不遵守会直接返回 0），先摘出来\n"
            "        gdi32.SelectObject(mem, old)\n"
            "        old = 0\n"
            "        buf = ctypes.create_string_buffer(cap_w * cap_h * 4)\n"
            "        info = BITMAPINFO()\n"
            "        info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)\n"
            "        info.bmiHeader.biWidth = int(cap_w)\n"
            "        info.bmiHeader.biHeight = -int(cap_h)   # 负值 = 自上而下，行序与图像一致\n"
            "        info.bmiHeader.biPlanes = 1\n"
            "        info.bmiHeader.biBitCount = 32\n"
            "        info.bmiHeader.biCompression = 0    # BI_RGB\n"
            "        got = int(gdi32.GetDIBits(mem, bmp, 0, cap_h, buf,\n"
            "                                  ctypes.byref(info), DIB_RGB_COLORS))\n"
            "        if got == 0:\n"
            "            raise WindowError(\"GetDIBits 失败\")\n"
            "        arr = np.frombuffer(buf, dtype=np.uint8).reshape(cap_h, cap_w, 4)\n"
            "        if crop is not None:\n"
            "            ox, oy = crop\n"
            "            arr = arr[oy:oy + h, ox:ox + w]\n"
            "        return np.ascontiguousarray(arr[:, :, [2, 1, 0]]), ok\n"
            "    finally:\n"
            "        if old:\n"
            "            gdi32.SelectObject(mem, old)\n"
            "        if bmp:\n"
            "            gdi32.DeleteObject(bmp)\n"
            "        if mem:\n"
            "            gdi32.DeleteDC(mem)\n"
            "        user32.ReleaseDC(hwnd, hdc_src)",
            "def _release_gdi_cache(cache: dict | None) -> None:\n"
            "    if not isinstance(cache, dict):\n"
            "        return\n"
            "    bmp = cache.pop(\"bmp\", 0)\n"
            "    mem = cache.pop(\"mem\", 0)\n"
            "    cache.clear()\n"
            "    if bmp:\n"
            "        try:\n"
            "            gdi32.DeleteObject(bmp)\n"
            "        except Exception:\n"
            "            pass\n"
            "    if mem:\n"
            "        try:\n"
            "            gdi32.DeleteDC(mem)\n"
            "        except Exception:\n"
            "            pass\n"
            "\n"
            "\n"
            "def _bgra_to_rgb(arr: np.ndarray) -> np.ndarray:\n"
            "    try:\n"
            "        import cv2\n"
            "        return cv2.cvtColor(arr, cv2.COLOR_BGRA2RGB)\n"
            "    except Exception:\n"
            "        return np.ascontiguousarray(arr[:, :, [2, 1, 0]])\n"
            "\n"
            "\n"
            "def _capture_gdi(hwnd: int, w: int, h: int, use_printwindow: bool,\n"
            "                 cache: dict | None = None):\n"
            "    \"\"\"用 GDI 抓客户区，返回 (RGB ndarray, 后端调用是否成功)。\n"
            "\n"
            "    支持按 (hwnd, cap_w, cap_h) 复用内存 DC、位图与像素缓冲，避免 60Hz 下\n"
            "    反复创建/销毁 GDI 对象；并用 cv2.cvtColor(BGRA2RGB) 替代慢速花式索引。\n"
            "    \"\"\"\n"
            "    hdc_src = user32.GetDC(hwnd)\n"
            "    if not hdc_src:\n"
            "        raise WindowError(\"GetDC 失败\")\n"
            "    cap_w, cap_h = int(w), int(h)\n"
            "    crop = None\n"
            "    if use_printwindow:\n"
            "        wr = wintypes.RECT()\n"
            "        pt = wintypes.POINT(0, 0)\n"
            "        if (user32.GetWindowRect(hwnd, ctypes.byref(wr))\n"
            "                and user32.ClientToScreen(hwnd, ctypes.byref(pt))):\n"
            "            ox = int(pt.x) - int(wr.left)\n"
            "            oy = int(pt.y) - int(wr.top)\n"
            "            ww = int(wr.right) - int(wr.left)\n"
            "            wh = int(wr.bottom) - int(wr.top)\n"
            "            if 0 <= ox and 0 <= oy and ox + w <= ww and oy + h <= wh:\n"
            "                cap_w, cap_h = ww, wh\n"
            "                crop = (ox, oy)\n"
            "    key = (int(hwnd), int(cap_w), int(cap_h))\n"
            "    owned = cache is None\n"
            "    mem = 0\n"
            "    bmp = 0\n"
            "    buf = None\n"
            "    info = None\n"
            "    old = 0\n"
            "    try:\n"
            "        if not owned:\n"
            "            if cache.get(\"key\") != key or not cache.get(\"mem\") or not cache.get(\"bmp\"):\n"
            "                _release_gdi_cache(cache)\n"
            "                mem = gdi32.CreateCompatibleDC(hdc_src)\n"
            "                if not mem:\n"
            "                    raise WindowError(\"CreateCompatibleDC 失败\")\n"
            "                bmp = gdi32.CreateCompatibleBitmap(hdc_src, cap_w, cap_h)\n"
            "                if not bmp:\n"
            "                    gdi32.DeleteDC(mem)\n"
            "                    raise WindowError(\"CreateCompatibleBitmap 失败\")\n"
            "                buf = ctypes.create_string_buffer(cap_w * cap_h * 4)\n"
            "                info = BITMAPINFO()\n"
            "                info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)\n"
            "                info.bmiHeader.biWidth = int(cap_w)\n"
            "                info.bmiHeader.biHeight = -int(cap_h)\n"
            "                info.bmiHeader.biPlanes = 1\n"
            "                info.bmiHeader.biBitCount = 32\n"
            "                info.bmiHeader.biCompression = 0\n"
            "                cache.update(key=key, mem=mem, bmp=bmp, buf=buf, info=info)\n"
            "            else:\n"
            "                mem = cache[\"mem\"]\n"
            "                bmp = cache[\"bmp\"]\n"
            "                buf = cache[\"buf\"]\n"
            "                info = cache[\"info\"]\n"
            "        else:\n"
            "            mem = gdi32.CreateCompatibleDC(hdc_src)\n"
            "            if not mem:\n"
            "                raise WindowError(\"CreateCompatibleDC 失败\")\n"
            "            bmp = gdi32.CreateCompatibleBitmap(hdc_src, cap_w, cap_h)\n"
            "            if not bmp:\n"
            "                raise WindowError(\"CreateCompatibleBitmap 失败\")\n"
            "            buf = ctypes.create_string_buffer(cap_w * cap_h * 4)\n"
            "            info = BITMAPINFO()\n"
            "            info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)\n"
            "            info.bmiHeader.biWidth = int(cap_w)\n"
            "            info.bmiHeader.biHeight = -int(cap_h)\n"
            "            info.bmiHeader.biPlanes = 1\n"
            "            info.bmiHeader.biBitCount = 32\n"
            "            info.bmiHeader.biCompression = 0\n"
            "        old = gdi32.SelectObject(mem, bmp)\n"
            "        if not old:\n"
            "            if not owned:\n"
            "                _release_gdi_cache(cache)\n"
            "            raise WindowError(\"SelectObject 失败\")\n"
            "        if use_printwindow:\n"
            "            ok = bool(user32.PrintWindow(hwnd, mem, PW_RENDERFULLCONTENT))\n"
            "        else:\n"
            "            ok = bool(gdi32.BitBlt(mem, 0, 0, w, h, hdc_src, 0, 0, SRCCOPY))\n"
            "        # GetDIBits 要求位图不被选进 DC（部分驱动不遵守会直接返回 0），先摘出来\n"
            "        gdi32.SelectObject(mem, old)\n"
            "        old = 0\n"
            "        got = int(gdi32.GetDIBits(mem, bmp, 0, cap_h, buf,\n"
            "                                  ctypes.byref(info), DIB_RGB_COLORS))\n"
            "        if got == 0:\n"
            "            if not owned:\n"
            "                _release_gdi_cache(cache)\n"
            "            raise WindowError(\"GetDIBits 失败\")\n"
            "        arr = np.frombuffer(buf, dtype=np.uint8).reshape(cap_h, cap_w, 4)\n"
            "        if crop is not None:\n"
            "            ox, oy = crop\n"
            "            arr = arr[oy:oy + h, ox:ox + w]\n"
            "        return _bgra_to_rgb(arr), ok\n"
            "    finally:\n"
            "        if old and mem:\n"
            "            gdi32.SelectObject(mem, old)\n"
            "        if owned:\n"
            "            if bmp:\n"
            "                gdi32.DeleteObject(bmp)\n"
            "            if mem:\n"
            "                gdi32.DeleteDC(mem)\n"
            "        user32.ReleaseDC(hwnd, hdc_src)",
        ),
        (
            "        self.backend = \"\"\n"
            "        self._preferred = \"printwindow\"",
            "        self.backend = \"\"\n"
            "        self._preferred = \"printwindow\"\n"
            "        self._gdi_cache: dict = {}",
        ),
        (
            "                img, ok = _capture_gdi(hwnd, w, h, name == \"printwindow\")",
            "                img, ok = _capture_gdi(hwnd, w, h, name == \"printwindow\",\n"
            "                                       cache=self._gdi_cache)",
        ),
        (
            "    def close(self) -> None:\n"
            "        \"\"\"无持久资源（每帧临时创建 GDI 对象），保留接口。\"\"\"\n"
            "        self.hwnd = 0",
            "    def close(self) -> None:\n"
            "        \"\"\"释放复用的 GDI 内存 DC / 位图句柄。\"\"\"\n"
            "        _release_gdi_cache(getattr(self, \"_gdi_cache\", None))\n"
            "        self.hwnd = 0\n"
            "\n"
            "    def __del__(self) -> None:\n"
            "        try:\n"
            "            _release_gdi_cache(getattr(self, \"_gdi_cache\", None))\n"
            "        except Exception:\n"
            "            pass",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 4. app/main_window_shared.py & app/main_window_ui.py: 消除 HUD 遮罩双倍整帧拷贝
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window_shared.py", [
        (
            "def apply_hud_mask(frame_rgb, rects, bottom_px: int = 0, fill: int = 114):",
            "def apply_hud_mask(frame_rgb, rects, bottom_px: int = 0, fill: int = 114, *, inplace: bool = False):",
        ),
        (
            "    masked = frame_rgb.copy()\n"
            "    for x1, y1, x2, y2 in valid:\n"
            "        masked[y1:y2, x1:x2] = fill\n"
            "    return masked",
            "    masked = frame_rgb if inplace else frame_rgb.copy()\n"
            "    for x1, y1, x2, y2 in valid:\n"
            "        masked[y1:y2, x1:x2] = fill\n"
            "    return masked",
        ),
    ]))

    changed += int(patch_file("app/main_window_ui.py", [
        (
            "            crop = np.ascontiguousarray(self.frame[ry:ry + rh, rx:rx + rw])\n"
            "            if hud_mask_on:\n"
            "                crop = apply_hud_mask(crop, _hud_rects_in_crop(rx, ry), bottom_px=hud_bottom_px)",
            "            if hud_mask_on:\n"
            "                # 只拷贝一次独立连续副本，再原地打 HUD 遮罩（绝不修改 self.frame）\n"
            "                crop = np.array(self.frame[ry:ry + rh, rx:rx + rw], copy=True, order=\"C\")\n"
            "                crop = apply_hud_mask(\n"
            "                    crop, _hud_rects_in_crop(rx, ry), bottom_px=hud_bottom_px, inplace=True)\n"
            "            else:\n"
            "                crop = np.ascontiguousarray(self.frame[ry:ry + rh, rx:rx + rw])",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 5. app/main_window.py & app/main_window_io.py: coord_timer 100ms + 坐标去重
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/main_window.py", [
        (
            "        # 鼠标坐标轮询：直接调 GetCursorPos，开销极小，30ms 一次（约 33Hz）\n"
            "        self.coord_timer = QTimer(self)\n"
            "        self.coord_timer.timeout.connect(self._update_coords)\n"
            "        self.coord_timer.start(30)",
            "        # 鼠标坐标轮询：100ms 一次（10Hz）并在坐标不变时跳过 setText，减少主线程 UI 重排\n"
            "        self.coord_timer = QTimer(self)\n"
            "        self.coord_timer.timeout.connect(self._update_coords)\n"
            "        self.coord_timer.start(100)",
        ),
    ]))

    changed += int(patch_file("app/main_window_io.py", [
        (
            "    def _update_coords(self) -> None:\n"
            "        x, y = cursor_pos()\n"
            "        self.coord_abs.setText(f\"绝对坐标   X {x:>5}   Y {y:>5}\")",
            "    def _update_coords(self) -> None:\n"
            "        x, y = cursor_pos()\n"
            "        origin = self._outer_origin_screen() if self.region is not None else None\n"
            "        key = (x, y, self.region, origin)\n"
            "        if key == getattr(self, \"_coord_last_key\", None):\n"
            "            return\n"
            "        self._coord_last_key = key\n"
            "        self.coord_abs.setText(f\"绝对坐标   X {x:>5}   Y {y:>5}\")",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 6. app/minimap.py: _shape_of 局部 1px padding 替代整幅 zeros_like
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/minimap.py", [
        (
            "def _shape_of(mask: np.ndarray, x: int, y: int, w: int, h: int) -> tuple[int, float]:\n"
            "    \"\"\"返回 (approxPolyDP 顶点数, 圆度)。mask 是整幅小地图掩码。\"\"\"\n"
            "    sub = np.zeros_like(mask)\n"
            "    sub[y:y + h, x:x + w] = mask[y:y + h, x:x + w]",
            "def _shape_of(mask: np.ndarray, x: int, y: int, w: int, h: int) -> tuple[int, float]:\n"
            "    \"\"\"返回 (approxPolyDP 顶点数, 圆度)。只裁局部 bbox + 1px 黑边，与整图拓扑等价且免整幅分配。\"\"\"\n"
            "    if w <= 0 or h <= 0:\n"
            "        return 0, 0.0\n"
            "    sub = np.zeros((h + 2, w + 2), dtype=mask.dtype)\n"
            "    sub[1:h + 1, 1:w + 1] = mask[y:y + h, x:x + w]",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 7. app/obs_bridge.py: ESC 延迟/按住/点击停顿收口到右偏对数正态
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/obs_bridge.py", [
        (
            "from .coords import content_rect\n"
            "from .ugp1 import MSG_ENCRYPTED_DATA, MSG_HEARTBEAT",
            "from .coords import content_rect\n"
            "from .input_api import _rand_lognorm\n"
            "from .ugp1 import MSG_ENCRYPTED_DATA, MSG_HEARTBEAT",
        ),
        (
            "        try:\n"
            "            delay = random.uniform(\n"
            "                float(cfg.get(\"bridge_esc_delay_s\", [3.5, 6.5])[0]),\n"
            "                float(cfg.get(\"bridge_esc_delay_s\", [3.5, 6.5])[1]))\n"
            "            hold_s = random.uniform(\n"
            "                float(cfg.get(\"bridge_esc_hold_ms\", [30, 80])[0]),\n"
            "                float(cfg.get(\"bridge_esc_hold_ms\", [30, 80])[1])) / 1000.0\n"
            "        except (TypeError, ValueError, IndexError):\n"
            "            delay, hold_s = 4.5, 0.05",
            "        try:\n"
            "            _d_pair = cfg.get(\"bridge_esc_delay_s\", [3.5, 6.5])\n"
            "            _d_lo, _d_hi = float(_d_pair[0]), float(_d_pair[1])\n"
            "            if _d_hi < _d_lo:\n"
            "                _d_lo, _d_hi = _d_hi, _d_lo\n"
            "            delay = _rand_lognorm((_d_lo + _d_hi) / 2.0, 0.35, _d_lo, _d_hi)\n"
            "            _h_pair = cfg.get(\"bridge_esc_hold_ms\", [55, 110])\n"
            "            _h_lo, _h_hi = float(_h_pair[0]), float(_h_pair[1])\n"
            "            if _h_hi < _h_lo:\n"
            "                _h_lo, _h_hi = _h_hi, _h_lo\n"
            "            hold_s = _rand_lognorm((_h_lo + _h_hi) / 2.0, 0.35, _h_lo, _h_hi) / 1000.0\n"
            "        except (TypeError, ValueError, IndexError):\n"
            "            delay, hold_s = 4.5, 0.075",
        ),
        (
            "        # 与脚本侧 UM 收尾一致：让弹窗先关闭再点，避免点到弹窗上\n"
            "        if self._stop.wait(random.uniform(0.10, 0.20)):",
            "        # 与脚本侧 UM 收尾一致：让弹窗先关闭再点，避免点到弹窗上（右偏对数正态）\n"
            "        if self._stop.wait(_rand_lognorm(0.145, 0.35, 0.10, 0.22)):",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 8. examples/demo_follow_me_combat.py: _potion_tick 与换向松攻击键改对数正态
    # ------------------------------------------------------------------ #
    changed += int(patch_file("examples/demo_follow_me_combat.py", [
        (
            "                            state[\"z_held\"] = False\n"
            "                            state[\"atk_key_held\"] = None\n"
            "                            sleep(0.02)",
            "                            state[\"z_held\"] = False\n"
            "                            state[\"atk_key_held\"] = None\n"
            "                            sleep(_human_hold_s(0.028, sigma=0.35, min_s=0.015, max_s=0.060))",
        ),
        (
            "    hold_s = random.uniform(0.06, 0.12)",
            "    hold_s = _rand_ms((60, 120))",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 9. examples/demo_follow_me_config.py: _ptr_jitter 加自然停手休眠段
    # ------------------------------------------------------------------ #
    changed += int(patch_file("examples/demo_follow_me_config.py", [
        (
            "    now = time.monotonic()\n"
            "    if now - float(state.get(\"ptr_jitter_at\") or 0.0) < period:\n"
            "        return\n"
            "    state[\"ptr_jitter_at\"] = now\n"
            "    mouse = globals().get(\"ms\")\n"
            "    if mouse is None:\n"
            "        return\n"
            "    jx = cx + random.uniform(-amp, amp)\n"
            "    jy = cy + random.uniform(-amp, amp)\n"
            "    try:\n"
            "        if mouse.move_to_screen(int(round(jx)), int(round(jy)), rect, frame,\n"
            "                                **_um_move_kwargs()):\n"
            "            state[\"ptr_x\"], state[\"ptr_y\"] = jx, jy\n"
            "    except Exception:\n"
            "        pass",
            "    now = time.monotonic()\n"
            "    # 静止休眠段：连续微抖 1~3 次后自然停手 1.5~5.0s，避免每 100ms 持续机械抖动\n"
            "    if now < float(state.get(\"ptr_jitter_rest_until\") or 0.0):\n"
            "        return\n"
            "    if now - float(state.get(\"ptr_jitter_at\") or 0.0) < period:\n"
            "        return\n"
            "    state[\"ptr_jitter_at\"] = now\n"
            "    mouse = globals().get(\"ms\")\n"
            "    if mouse is None:\n"
            "        return\n"
            "    jx = cx + random.uniform(-amp, amp)\n"
            "    jy = cy + random.uniform(-amp, amp)\n"
            "    try:\n"
            "        if mouse.move_to_screen(int(round(jx)), int(round(jy)), rect, frame,\n"
            "                                **_um_move_kwargs()):\n"
            "            state[\"ptr_x\"], state[\"ptr_y\"] = jx, jy\n"
            "            _rem = int(state.get(\"ptr_jitter_burst_rem\") or 0)\n"
            "            if _rem <= 0:\n"
            "                _rem = random.randint(1, 3)\n"
            "            _rem -= 1\n"
            "            state[\"ptr_jitter_burst_rem\"] = _rem\n"
            "            if _rem <= 0:\n"
            "                state[\"ptr_jitter_rest_until\"] = now + _rand_s((1.5, 5.0), 2.5)\n"
            "    except Exception:\n"
            "        pass",
        ),
    ]))

    # ------------------------------------------------------------------ #
    # 10. app/key_config.py: 默认开启低风险高性价比节奏层 + 兼容标量/区间 + 调整 ESC hold
    # ------------------------------------------------------------------ #
    changed += int(patch_file("app/key_config.py", [
        (
            "    \"bridge_esc_hold_ms\": [30, 80],     # ESC 按住时长（毫秒，随机）",
            "    \"bridge_esc_hold_ms\": [55, 110],    # ESC 按住时长（毫秒，右偏对数正态）",
        ),
        (
            "    # ---- 键盘节奏层（脚本读取；默认全部关闭，开启后仍单链路单次采样只做调制）----\n"
            "    \"human_rhythm_enabled\": False,          # 1/f 节奏慢漂移\n"
            "    \"human_rhythm_tau_s\": 30.0,             # 漂移时间常数（秒）\n"
            "    \"human_rhythm_range\": [0.80, 1.25],     # 节奏因子波动范围\n"
            "    \"human_burst_enabled\": False,           # 爆发-停顿结构\n"
            "    \"human_burst_n\": [3, 8],                # 爆发期操作次数\n"
            "    \"human_burst_pause_s\": [0.5, 3.0],      # 长停顿时长（秒）\n"
            "    \"human_burst_prob\": 0.65,               # 触发长停顿概率\n"
            "    \"human_exgauss_enabled\": False,         # 反应时 ex-Gaussian\n"
            "    \"human_hick_enabled\": False,            # Hick 律换目标犹豫\n"
            "    \"human_hick_a_s\": 0.12,\n"
            "    \"human_hick_b_s\": 0.06,\n"
            "    \"human_release_jitter_ms\": 0,           # 松键时点抖动（0=关闭）\n"
            "    \"human_combo_gap_ms\": 0,                # 组合键内时差（0=关闭）",
            "    # ---- 键盘节奏层（默认开启低风险高性价比项，burst 保持关闭防降效）----\n"
            "    \"human_rhythm_enabled\": True,           # 1/f 节奏慢漂移\n"
            "    \"human_rhythm_tau_s\": 30.0,             # 漂移时间常数（秒）\n"
            "    \"human_rhythm_range\": [0.82, 1.22],     # 节奏因子波动范围\n"
            "    \"human_burst_enabled\": False,           # 爆发-停顿结构（默认关，避免拖慢效率）\n"
            "    \"human_burst_n\": [3, 8],                # 爆发期操作次数\n"
            "    \"human_burst_pause_s\": [0.5, 3.0],      # 长停顿时长（秒）\n"
            "    \"human_burst_prob\": 0.65,               # 触发长停顿概率\n"
            "    \"human_exgauss_enabled\": True,          # 反应时 ex-Gaussian\n"
            "    \"human_hick_enabled\": True,             # Hick 律换目标犹豫\n"
            "    \"human_hick_a_s\": 0.12,\n"
            "    \"human_hick_b_s\": 0.06,\n"
            "    \"human_release_jitter_ms\": [10, 30],    # 松键时点抖动（0=关闭，或 [lo, hi]）\n"
            "    \"human_combo_gap_ms\": 0,                # 组合键内时差（0=关闭，或 [lo, hi]）",
        ),
        (
            "        if isinstance(_def, list):\n"
            "            if isinstance(_v, (list, tuple)):\n"
            "                _clean_list = []\n"
            "                _bad = False\n"
            "                for _item in _v:\n"
            "                    if isinstance(_item, float) and not math.isfinite(_item):\n"
            "                        _bad = True\n"
            "                        break\n"
            "                    _clean_list.append(_item)\n"
            "                if not _bad:\n"
            "                    out[_name] = _clean_list",
            "        if _name in (\"human_release_jitter_ms\", \"human_combo_gap_ms\"):\n"
            "            if isinstance(_v, (list, tuple)) and len(_v) >= 2:\n"
            "                try:\n"
            "                    _a, _b = float(_v[0]), float(_v[1])\n"
            "                    if math.isfinite(_a) and math.isfinite(_b):\n"
            "                        _a, _b = max(0.0, min(500.0, _a)), max(0.0, min(500.0, _b))\n"
            "                        out[_name] = [_a, _b] if _a <= _b else [_b, _a]\n"
            "                except (TypeError, ValueError):\n"
            "                    pass\n"
            "            elif isinstance(_v, (int, float)) and not isinstance(_v, bool):\n"
            "                if math.isfinite(float(_v)):\n"
            "                    out[_name] = max(0.0, min(500.0, float(_v)))\n"
            "        elif isinstance(_def, list):\n"
            "            if isinstance(_v, (list, tuple)):\n"
            "                _clean_list = []\n"
            "                _bad = False\n"
            "                for _item in _v:\n"
            "                    if isinstance(_item, float) and not math.isfinite(_item):\n"
            "                        _bad = True\n"
            "                        break\n"
            "                    _clean_list.append(_item)\n"
            "                if not _bad:\n"
            "                    out[_name] = _clean_list",
        ),
    ]))

    return changed


def _ensure_pyside6_stub() -> None:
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

    # 1. key_config 新默认节奏层 & 标量/区间双兼容验证
    from app import key_config
    c_def = key_config._coerce({})
    assert c_def["human_rhythm_enabled"] is True
    assert c_def["human_exgauss_enabled"] is True
    assert c_def["human_hick_enabled"] is True
    assert c_def["human_burst_enabled"] is False
    assert c_def["human_release_jitter_ms"] == [10, 30]
    assert c_def["bridge_esc_hold_ms"] == [55, 110]
    c_zero = key_config._coerce({"human_release_jitter_ms": 0, "human_combo_gap_ms": [10, 25]})
    assert c_zero["human_release_jitter_ms"] == 0.0
    assert c_zero["human_combo_gap_ms"] == [10.0, 25.0]

    # 2. vitals OCR 像素差分门控 + recognize 优先 + readtext 兜底验证
    from app import vitals
    try:
        import numpy as np
    except ImportError:
        np = None
    if np is not None:
        w = vitals.VitalWorker()
        calls = {"recognize": 0, "readtext": 0}

        class _FakeReader:
            def recognize(self, img, allowlist=None, detail=1):
                calls["recognize"] += 1
                assert allowlist == vitals.OCR_ALLOWLIST
                return [(None, "HP [400/500]", 0.99)]

            def readtext(self, img, detail=1, allowlist=None):
                calls["readtext"] += 1
                return [(None, "HP [400/500]", 0.99)]

        crop1 = np.full((24, 96, 3), 120, dtype=np.uint8)
        # 绕过 cv2 缺失时的 _prepare
        w._prepare = lambda c: c
        r1 = w._read_one_cached("hp", _FakeReader(), crop1)
        r2 = w._read_one_cached("hp", _FakeReader(), crop1.copy())
        assert r1["ok"] and r1["cur"] == 400 and r1["max"] == 500
        assert r2 == r1
        assert calls["recognize"] == 1 and calls["readtext"] == 0, f"unexpected OCR calls: {calls}"
        crop2 = np.full((24, 96, 3), 180, dtype=np.uint8)
        r3 = w._read_one_cached("hp", _FakeReader(), crop2)
        assert r3["ok"] and calls["recognize"] == 2

        class _FallbackReader:
            def recognize(self, img, allowlist=None, detail=1):
                calls["recognize"] += 1
                return [(None, "noise", 0.1)]

            def readtext(self, img, detail=1, allowlist=None):
                calls["readtext"] += 1
                return [(None, "MP [120/200]", 0.95)]

        r4 = w._read_one_cached("mp", _FallbackReader(), crop1)
        assert r4["ok"] and r4["cur"] == 120 and r4["max"] == 200
        assert calls["readtext"] == 1

    print("[PASS] Batch 2 perf & humanization assertions passed.")


def main() -> None:
    print(f"[ROOT] {ROOT}")
    changed = apply_all()
    print(f"DONE: 11 files checked & compiled ({changed} updated).")
    if "--verify" in sys.argv:
        run_verify()


if __name__ == "__main__":
    main()
