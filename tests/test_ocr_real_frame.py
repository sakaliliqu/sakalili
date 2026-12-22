"""用真实全屏诊断帧验证 OCR 地图识别链路（1920x1080 级）。"""
import sys, os, json, time
import cv2, numpy as np

sys.path.insert(0, r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\app")
import minimap_autoframe as maf
import easyocr

FRAME = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\logs\minimap_diag\fullmap_lost_20261214_144848.png"
ALIAS_JSON = r"E:\w11\XUEXI\mxdjson\data\client\local_maps.json"
OCR_TITLE_EXTEND_UP = 35

img = cv2.imread(FRAME)  # 诊断图是 cv2.imwrite 写的 BGR，路径无中文
if img is None:
    # 兜底：中文路径用 imdecode
    img = cv2.imdecode(np.fromfile(FRAME, dtype=np.uint8), cv2.IMREAD_COLOR)
H, W = img.shape[:2]
print(f"Frame: {W}x{H}")

box = maf.find_inner_box(img)
print(f"find_inner_box: {box}")
if not box.get("ok"):
    print("!!! 没找到画布框"); sys.exit(1)

bx, by, bw, bh = box["x"], box["y"], box["w"], box["h"]
print(f"canvas box: x={bx} y={by} w={bw} h={bh}")

auto_box = [bx, by, bw, bh]
ext_top = max(0, by - OCR_TITLE_EXTEND_UP)
crop = img[ext_top:by + bh, bx:bx + bw]
print(f"OCR crop (含标题栏): {crop.shape}")
cv2.imencode(".png", crop)[1].tofile(
    r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\tests\real_ocr_crop.png")

reader = easyocr.Reader(['ch_sim', 'en'], gpu=True, verbose=False)

for scale in (2, 3, 4):
    big = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    t0 = time.time()
    r = reader.readtext(big, detail=1)
    dt = time.time() - t0
    texts = [(str(t).strip().replace(" ", ""), float(c)) for _, t, c in (r or []) if str(t).strip()]
    print(f"\n[scale={scale}] {big.shape[1]}x{big.shape[0]} {dt*1000:.0f}ms → {texts}")

# 用 scale=3 的结果做匹配
big = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
r = reader.readtext(big, detail=1)
joined = "".join(str(t).strip().replace(" ", "") for _, t, _ in (r or []) if str(t).strip())
print(f"\njoined='{joined}'")

with open(ALIAS_JSON, encoding="utf-8") as f:
    all_maps = json.load(f)
idx = {}
for e in all_maps:
    for a in (e.get("ocr_aliases") or []):
        if a:
            idx[a] = e
print(f"alias index: {len(idx)}")

def match(text):
    if not text or len(text) < 2:
        return None
    for alias, entry in idx.items():
        if alias in text or text in alias:
            return (entry, alias, "substring")
    best_s, best_hit = 0.0, None
    for alias, entry in idx.items():
        s = len(set(alias) & set(text)) / max(len(set(alias) | set(text)), 1)
        if s > best_s:
            best_s, best_hit = s, (entry, alias)
    if best_s > 0.35:
        return (best_hit[0], best_hit[1], f"jaccard={best_s:.2f}")
    return None

m = match(joined)
if m:
    entry, alias, reason = m
    print(f"✅ MAP HIT: id={entry.get('map_id')} alias='{alias}' reason={reason} "
          f"street={entry.get('street')} name={entry.get('name_cn')}")
    mid = str(entry.get("map_id"))
    p = rf"E:\w11\XUEXI\mxdjson\data\maps\{mid}.json"
    print(f"maps json exists: {os.path.isfile(p)} → {p}")
else:
    print("❌ NO MATCH")
