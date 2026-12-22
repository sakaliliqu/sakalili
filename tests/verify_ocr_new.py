"""验证新 OCR 参数（ext 45/60/75, 左-8 右+40, 放大4x/6x）能否读出磨菇村地图名。"""
import sys, json
import cv2, numpy as np
sys.path.insert(0, r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\app")
import easyocr

img = cv2.imdecode(np.fromfile(
    r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\tests\lkvm_frame.png",
    dtype=np.uint8), cv2.IMREAD_COLOR)
bx, by, bw, bh = 293, 239, 101, 57

with open(r"E:\w11\XUEXI\mxdjson\data\client\local_maps.json", encoding="utf-8") as f:
    all_maps = json.load(f)
idx = {}
for e in all_maps:
    for a in (e.get("ocr_aliases") or []):
        if a:
            idx[a] = e

def match(text):
    if not text or len(text) < 2:
        return None
    for alias, e in idx.items():
        if alias in text or text in alias:
            return (e, alias, "sub")
    bs, best = 0.0, None
    for alias, e in idx.items():
        s = len(set(alias) & set(text)) / max(len(set(alias) | set(text)), 1)
        if s > bs:
            bs, best = s, (e, alias)
    return (best[0], best[1], f"jac={bs:.2f}") if bs > 0.35 else None

reader = easyocr.Reader(['ch_sim', 'en'], gpu=True, verbose=False)

for ext in (45, 60, 75):
    cx0 = max(0, bx - 8)
    cx1 = min(img.shape[1], bx + bw + 40)
    crop = img[max(0, by - ext):by + bh, cx0:cx1]
    for scale in (4, 6):
        big = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        r = reader.readtext(big, detail=1)
        toks = [(str(t).strip().replace(" ", ""), round(float(c), 2))
                for _, t, c in (r or []) if str(t).strip()]
        joined = "".join(t for t, _ in toks)
        m = match(joined)
        v = (f"HIT id={m[0].get('map_id')} '{m[1]}' {m[2]}" if m else "no-match")
        print(f"ext={ext:2d} sc={scale} {crop.shape[1]:3d}x{crop.shape[0]:3d} {toks} -> {v}")
