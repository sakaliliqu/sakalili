#!/usr/bin/env python3
"""幂等应用 i5 + GTX 1060 6G 的 P0 / P1 识别架构优化补丁。

在仓库根目录运行：
    python tools/apply_p0_p1_opt.py

包含：
1. [P0] app/detector.py: Pascal (CC < 7.0, GTX 1060) 强制 FP32，仅 Volta/Turing+ 启用 FP16；缓存 tag 升至 v3。
2. [P0] app/main_window_capture.py & app/main_window_shared.py: 抓帧即打 capture_ts，修正快照 age_ms。
3. [P0] app/main_window_minimap.py: 自动框仅裁左上角 ROI 转 BGR（免 1080p 整帧转色）。
4. [P1] app/detector.py + app/live_results.py + app/main_window_shared.py + examples/demo_follow_me_vision.py:
        主角色名字/帽子/五角星 CV 在 DetectWorker 内复用同一帧计算并随快照打包，消除跨帧错位。
"""

from __future__ import annotations

import ast
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _patch(rel_path: str, old: str, new: str, marker: str) -> bool:
    path = os.path.join(ROOT, rel_path)
    with open(path, "r", encoding="utf-8") as fh:
        src = fh.read()
    if marker in src:
        print(f"[SKIP] {rel_path}: 已应用 ({marker})")
        return False
    if old not in src:
        raise RuntimeError(f"[FAIL] {rel_path}: 未找到锚点\n{old[:160]}")
    dst = src.replace(old, new, 1)
    ast.parse(dst, filename=path)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(dst)
    print(f"[OK]   {rel_path}: 已应用 ({marker})")
    return True


def main() -> int:
    # 1. app/detector.py: cache tag v3 + Detection cv fields + Pascal FP32
    _patch(
        "app/detector.py",
        '    display_xyxy: tuple[float, float, float, float] | None = None\n',
        '    display_xyxy: tuple[float, float, float, float] | None = None\n'
        '    cv_star: float | None = None\n'
        '    cv_name: float | None = None\n'
        '    cv_hat: float | None = None\n',
        "cv_star: float | None = None",
    )
    _patch(
        "app/detector.py",
        '_FAST_TAG = "ts_v2"        # TorchScript 缓存键版本标记（P3-H1: 修复 half=True 后递增）\n'
        '_FAST_TAG_ONNX = "onnx_v2" # ONNX Runtime 缓存键版本标记（P3-H1: 修复 half=True 后递增）',
        '_FAST_TAG = "ts_v3"        # P0: Pascal(GTX1060) 强制 FP32 后递增\n'
        '_FAST_TAG_ONNX = "onnx_v3" # P0: Pascal(GTX1060) 强制 FP32 后递增',
        '_FAST_TAG_ONNX = "onnx_v3"',
    )
    _patch(
        "app/detector.py",
        '    @staticmethod\n    def _cuda_index(device, torch):',
        '    @staticmethod\n'
        '    def _gpu_supports_fast_fp16(cuda_idx: int | None) -> bool:\n'
        '        """仅 Volta/Turing+ (CC >= 7.0, 含 Tensor Core) 启用 FP16；Pascal(GTX 1060, CC 6.1) 强制 FP32。"""\n'
        '        if cuda_idx is None:\n'
        '            return False\n'
        '        try:\n'
        '            import torch\n'
        '            major, _minor = torch.cuda.get_device_capability(int(cuda_idx))\n'
        '            return int(major) >= 7\n'
        '        except Exception:\n'
        '            return False\n\n'
        '    @staticmethod\n    def _cuda_index(device, torch):',
        "def _gpu_supports_fast_fp16",
    )
    _patch(
        "app/detector.py",
        '    def _ensure_torchscript(self, path: str, cuda_idx: int) -> tuple[str, bool]:\n'
        '        """返回 (TorchScript 文件路径, 是否 FP16)。命中缓存则直接复用。"""\n'
        '        cache_dir, ts16 = self._ts_cache_paths(path, "ts16")\n'
        '        if os.path.isfile(ts16) and os.path.getsize(ts16) > 0:\n'
        '            return ts16, True\n'
        '        _, ts32 = self._ts_cache_paths(path, "ts32")\n'
        '        if os.path.isfile(ts32) and os.path.getsize(ts32) > 0:\n'
        '            return ts32, False\n'
        '        from ultralytics import YOLO\n\n'
        '        os.makedirs(cache_dir, exist_ok=True)\n'
        '        last_exc: Exception | None = None\n'
        '        for use_half, ts_path in ((True, ts16), (False, ts32)):',
        '    def _ensure_torchscript(self, path: str, cuda_idx: int) -> tuple[str, bool]:\n'
        '        """返回 (TorchScript 文件路径, 是否 FP16)。命中缓存则直接复用。"""\n'
        '        allow_fp16 = self._gpu_supports_fast_fp16(cuda_idx)\n'
        '        cache_dir, ts16 = self._ts_cache_paths(path, "ts16")\n'
        '        if allow_fp16 and os.path.isfile(ts16) and os.path.getsize(ts16) > 0:\n'
        '            return ts16, True\n'
        '        _, ts32 = self._ts_cache_paths(path, "ts32")\n'
        '        if os.path.isfile(ts32) and os.path.getsize(ts32) > 0:\n'
        '            return ts32, False\n'
        '        from ultralytics import YOLO\n\n'
        '        os.makedirs(cache_dir, exist_ok=True)\n'
        '        last_exc: Exception | None = None\n'
        '        plans = ((True, ts16), (False, ts32)) if allow_fp16 else ((False, ts32),)\n'
        '        for use_half, ts_path in plans:',
        "allow_fp16 = self._gpu_supports_fast_fp16(cuda_idx)",
    )
    _patch(
        "app/detector.py",
        '        cache_dir, f16 = self._onnx_cache_paths(path, "fp16")\n'
        '        if cuda_idx is not None and os.path.isfile(f16) and os.path.getsize(f16) > 0:\n'
        '            return f16, True\n'
        '        _, f32 = self._onnx_cache_paths(path, "fp32")\n'
        '        if os.path.isfile(f32) and os.path.getsize(f32) > 0:\n'
        '            return f32, False\n'
        '        from ultralytics import YOLO\n\n'
        '        os.makedirs(cache_dir, exist_ok=True)\n'
        '        last_exc: Exception | None = None\n'
        '        plans = ((True, f16), (False, f32)) if cuda_idx is not None else ((False, f32),)',
        '        allow_fp16 = self._gpu_supports_fast_fp16(cuda_idx)\n'
        '        cache_dir, f16 = self._onnx_cache_paths(path, "fp16")\n'
        '        if allow_fp16 and os.path.isfile(f16) and os.path.getsize(f16) > 0:\n'
        '            return f16, True\n'
        '        _, f32 = self._onnx_cache_paths(path, "fp32")\n'
        '        if os.path.isfile(f32) and os.path.getsize(f32) > 0:\n'
        '            return f32, False\n'
        '        from ultralytics import YOLO\n\n'
        '        os.makedirs(cache_dir, exist_ok=True)\n'
        '        last_exc: Exception | None = None\n'
        '        plans = ((True, f16), (False, f32)) if allow_fp16 else ((False, f32),)',
        'plans = ((True, f16), (False, f32)) if allow_fp16',
    )

    # 2. app/live_results.py: expose optional cv_star/cv_name/cv_hat on Detection
    _patch(
        "app/live_results.py",
        '    __slots__ = ("cls_id", "name", "conf", "xyxy", "center", "screen_xyxy",\n'
        '                 "screen_center", "region", "image_size", "source", "seq", "ts", "zone")',
        '    __slots__ = ("cls_id", "name", "conf", "xyxy", "center", "screen_xyxy",\n'
        '                 "screen_center", "region", "image_size", "source", "seq", "ts", "zone",\n'
        '                 "cv_star", "cv_name", "cv_hat")',
        '"cv_star", "cv_name", "cv_hat"',
    )
    _patch(
        "app/live_results.py",
        '        self.seq = seq\n        self.ts = ts\n',
        '        self.seq = seq\n        self.ts = ts\n'
        '        _cs = raw.get("cv_star")\n'
        '        _cn = raw.get("cv_name")\n'
        '        _ch = raw.get("cv_hat")\n'
        '        self.cv_star = float(_cs) if _cs is not None else None\n'
        '        self.cv_name = float(_cn) if _cn is not None else None\n'
        '        self.cv_hat = float(_ch) if _ch is not None else None\n',
        "self.cv_star = float(_cs)",
    )

    # 3. app/main_window_capture.py: capture_ts + realme_cv meta
    _patch(
        "app/main_window_capture.py",
        '            "generation": int(getattr(self, "_map_generation", 0)),\n        }',
        '            "generation": int(getattr(self, "_map_generation", 0)),\n'
        '            "capture_ts": time.time(),\n'
        '            "realme_cv": {\n'
        '                "realme_id": str(self.key_config.get("realme_id") or "Sakalili"),\n'
        '                "realme_class": str(self.realme_class or "realme").lower().rstrip("*"),\n'
        '                "star_enabled": bool(self.key_config.get("realme_star_enabled", True)),\n'
        '                "hat_enabled": bool(self.key_config.get("realme_hat_enabled", False)),\n'
        '                "hat_hsv": list(self.key_config.get("realme_hat_hsv") or []),\n'
        '                "app_dir": app_dir(),\n'
        '            },\n        }',
        '"capture_ts": time.time()',
    )

    # 4. app/main_window_shared.py: use capture_ts in _publish & pass cv scores
    _patch(
        "app/main_window_shared.py",
        '            "seq": self._seq,\n            "ts": time.time(),\n',
        '            "seq": self._seq,\n            "ts": float(meta.get("capture_ts") or time.time()),\n',
        'float(meta.get("capture_ts") or time.time())',
    )
    _patch(
        "app/main_window_shared.py",
        '                 "xyxy": list(d.xyxy), "zone": d.zone,\n'
        '                 "region": list(d.region) if d.region else None}\n',
        '                 "xyxy": list(d.xyxy), "zone": d.zone,\n'
        '                 "region": list(d.region) if d.region else None,\n'
        '                 **({"cv_star": d.cv_star} if getattr(d, "cv_star", None) is not None else {}),\n'
        '                 **({"cv_name": d.cv_name} if getattr(d, "cv_name", None) is not None else {}),\n'
        '                 **({"cv_hat": d.cv_hat} if getattr(d, "cv_hat", None) is not None else {})}\n',
        '"cv_star": d.cv_star',
    )

    # 5. app/main_window_minimap.py: ROI-only RGB2BGR for autoframe
    _patch(
        "app/main_window_minimap.py",
        '    def _autoframe_roi(self):',
        '    def _find_autoframe_box(self, frame) -> dict:\n'
        '        """P0: 先裁左上角 ROI 再转 BGR，避免 1080p 整帧转色卡主线程。"""\n'
        '        roi = self._autoframe_roi()\n'
        '        if frame is None or cv2 is None:\n'
        '            return {"ok": False, "reason": "unavailable"}\n'
        '        fh, fw = frame.shape[:2]\n'
        '        if roi is None:\n'
        '            rx, ry, rw, rh = 0, 0, int(fw * minimap_autoframe.ROI_W_RATIO), int(fh * minimap_autoframe.ROI_H_RATIO)\n'
        '        else:\n'
        '            rx, ry, rw, rh = (int(v) for v in roi)\n'
        '        rx = max(0, min(rx, fw - 1))\n'
        '        ry = max(0, min(ry, fh - 1))\n'
        '        rw = max(1, min(rw, fw - rx))\n'
        '        rh = max(1, min(rh, fh - ry))\n'
        '        sub = frame[ry:ry + rh, rx:rx + rw]\n'
        '        if sub.size == 0:\n'
        '            return {"ok": False, "reason": "empty_roi"}\n'
        '        sub_bgr = cv2.cvtColor(sub, cv2.COLOR_RGB2BGR) if getattr(sub, "ndim", 0) == 3 else sub\n'
        '        res = minimap_autoframe.find_inner_box(sub_bgr, (0, 0, rw, rh))\n'
        '        if res.get("ok"):\n'
        '            res = dict(res)\n'
        '            res["x"] = int(res["x"]) + rx\n'
        '            res["y"] = int(res["y"]) + ry\n'
        '        return res\n\n'
        '    def _autoframe_roi(self):',
        "def _find_autoframe_box",
    )
    _patch(
        "app/main_window_minimap.py",
        '                    _af_frame = (cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)\n'
        '                                 if cv2 is not None and getattr(frame, "ndim", 0) == 3\n'
        '                                 else frame)\n'
        '                    res = minimap_autoframe.find_inner_box(\n'
        '                        _af_frame, self._autoframe_roi())',
        '                    res = self._find_autoframe_box(frame)',
        "res = self._find_autoframe_box(frame)",
    )
    _patch(
        "app/main_window_minimap.py",
        '                    _af_frame2 = (cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)\n'
        '                                  if cv2 is not None and getattr(frame, "ndim", 0) == 3\n'
        '                                  else frame)\n'
        '                    res = minimap_autoframe.find_inner_box(\n'
        '                        _af_frame2, self._autoframe_roi())',
        '                    res = self._find_autoframe_box(frame)',
        "_af_frame2_removed_marker",
    )

    # 6. examples/demo_follow_me_vision.py: prefer same-frame cv_star/cv_name/cv_hat if present
    _patch(
        "examples/demo_follow_me_vision.py",
        '        star = 0.0\n        if star_ctx is not None and _RP_STAR_ENABLED:\n'
        '            try:\n                star = _realme_star_score(star_ctx, det)\n'
        '            except Exception:\n                star = 0.0\n'
        '        nam = 0.0\n        if star_ctx is not None and _RP_NAME_ENABLED:\n'
        '            try:\n                nam = _realme_name_score(star_ctx, det)\n'
        '            except Exception:\n                nam = 0.0\n'
        '        hat = 0.0\n        if star_ctx is not None and CONFIG.get("realme_hat_enabled", False):\n'
        '            try:\n                hat = _realme_hat_score(star_ctx, det)\n'
        '            except Exception:\n                hat = 0.0',
        '        _pre_star = getattr(det, "cv_star", None)\n'
        '        if _pre_star is not None and _RP_STAR_ENABLED:\n'
        '            star = float(_pre_star)\n'
        '        elif star_ctx is not None and _RP_STAR_ENABLED:\n'
        '            try:\n                star = _realme_star_score(star_ctx, det)\n'
        '            except Exception:\n                star = 0.0\n'
        '        else:\n            star = 0.0\n'
        '        _pre_nam = getattr(det, "cv_name", None)\n'
        '        if _pre_nam is not None and _RP_NAME_ENABLED:\n'
        '            nam = float(_pre_nam)\n'
        '        elif star_ctx is not None and _RP_NAME_ENABLED:\n'
        '            try:\n                nam = _realme_name_score(star_ctx, det)\n'
        '            except Exception:\n                nam = 0.0\n'
        '        else:\n            nam = 0.0\n'
        '        _pre_hat = getattr(det, "cv_hat", None)\n'
        '        if _pre_hat is not None and CONFIG.get("realme_hat_enabled", False):\n'
        '            hat = float(_pre_hat)\n'
        '        elif star_ctx is not None and CONFIG.get("realme_hat_enabled", False):\n'
        '            try:\n                hat = _realme_hat_score(star_ctx, det)\n'
        '            except Exception:\n                hat = 0.0\n'
        '        else:\n            hat = 0.0',
        '_pre_star = getattr(det, "cv_star", None)',
    )
    print("全部 P0 / P1 优化补丁应用完成并通过语法校验。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
