"""直接对 minimap canvas 做 OCR 调试 + 看效果。"""
import sys, os, time
import cv2, numpy as np
from PIL import Image

sys.path.insert(0, r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\app")
from minimap_autoframe import find_inner_box
import easyocr

reader = easyocr.Reader(['ch_sim', 'en'], gpu=True, verbose=False)

TEST_DIR = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\build\stage\train\me_set2\images\train"
fname = "shot_20261121_185706_555.png"  # 选张清楚的
fpath = os.path.join(TEST_DIR, fname)

img = cv2.cvtColor(np.array(Image.open(fpath).convert("RGB")), cv2.COLOR_RGB2BGR)
print(f"Image: {img.shape}")

box = find_inner_box(img)
print(f"Box: {box}")
canvas = img[box['y']:box['y']+box['h'], box['x']:box['x']+box['w']]
ch, cw = canvas.shape[:2]
print(f"Canvas: {cw}x{ch}")

# 保存整张 canvas
cv2.imwrite(os.path.join(TEST_DIR, "debug_canvas.png"), canvas)

# 策略 A: 对整张 canvas OCR
print("\n--- A: OCR on whole canvas ---")
t0 = time.time()
r = reader.readtext(canvas, detail=1)
print(f"  {time.time()-t0:.2f}s results={len(r)}")
for bbox, text, conf in r:
    print(f"    '{text.strip()}' conf={conf:.2f}")

# 策略 B: 只取顶部 40% (标题栏区域)
top_h = max(30, int(ch * 0.35))
top = canvas[:top_h, :]
print(f"\n--- B: OCR on top 35% ({top.shape}) ---")
t0 = time.time()
r = reader.readtext(top, detail=1)
print(f"  {time.time()-t0:.2f}s results={len(r)}")
for bbox, text, conf in r:
    print(f"    '{text.strip()}' conf={conf:.2f}")
cv2.imwrite(os.path.join(TEST_DIR, "debug_top.png"), top)

# 策略 C: 放大 + 二值化
big = cv2.resize(top, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
gray = cv2.cvtColor(big, cv2.COLOR_BGR2GRAY)
_, bin_img = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
print(f"\n--- C: OCR on top-35% 4x enlarged + OTSU ---")
t0 = time.time()
r = reader.readtext(bin_img, detail=1)
print(f"  {time.time()-t0:.2f}s results={len(r)}")
for bbox, text, conf in r:
    print(f"    '{text.strip()}' conf={conf:.2f}")
cv2.imwrite(os.path.join(TEST_DIR, "debug_top_bin.png"), bin_img)

# 策略 D: 多张不同帧批量试
print("\n--- D: 批量测试多张 ---")
files = sorted([f for f in os.listdir(TEST_DIR) if f.endswith(".png") and "__" not in f and "副本" not in f])
for fname in files[:8]:
    fpath = os.path.join(TEST_DIR, fname)
    img = cv2.cvtColor(np.array(Image.open(fpath).convert("RGB")), cv2.COLOR_RGB2BGR)
    box = find_inner_box(img)
    if not box.get("ok"): continue
    canvas = img[box['y']:box['y']+box['h'], box['x']:box['x']+box['w']]
    top_h = max(25, int(canvas.shape[0] * 0.30))
    top = canvas[:top_h, :]
    big = cv2.resize(top, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
    gray = cv2.cvtColor(big, cv2.COLOR_BGR2GRAY)
    r = reader.readtext(gray, detail=1)
    texts = [t.strip() for _, t, _ in r if _.strip()]
    print(f"  {fname:40s} canvas={canvas.shape[1]}x{canvas.shape[0]} → {texts}")
