"""从 LKVM 共享内存读一帧真实画面，离线验证修复后的 find_inner_box。"""
import sys, os
import numpy as np
sys.path.insert(0, r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\app")
import minimap_autoframe as maf
from lkvm_shm import discover_shm_streams, LkvmShmReader

streams = discover_shm_streams(verify_active=False)
print("streams:", [(s.get("name"), s.get("width"), s.get("height")) for s in streams])
if not streams:
    print("NO STREAM"); raise SystemExit

name = streams[0]["name"]
r = LkvmShmReader(name)
try:
    got = r.read_bgr(wait_new=False, timeout=1.0)
finally:
    try:
        r.close()
    except Exception:
        pass
if isinstance(got, tuple):
    print("read_bgr tuple len=", len(got), "types=", [type(x).__name__ for x in got])
    bgr = next(x for x in got if hasattr(x, "shape"))
else:
    bgr = got
h, w = bgr.shape[:2]
print(f"frame: {w}x{h}")
out = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\tests\lkvm_frame.png"
import cv2
cv2.imencode(".png", bgr)[1].tofile(out)
print("saved", out)

# 尝试多种 ROI 跑检测
for label, roi in [
    ("default(full 40x50)", None),
    ("region(278,167) 40x50", (278, 167, int(w*0.40), int(h*0.50)) if False else None),
]:
    if roi is None:
        res = maf.find_inner_box(bgr)
    else:
        res = maf.find_inner_box(bgr, roi)
    print(f"[{label}] -> {res}")
