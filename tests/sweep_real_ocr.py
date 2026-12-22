"""真实帧上验证：不同 ext / scale 下 OCR 能否读出地图名并匹配。"""
import sys, json
import cv2, numpy as np
sys.path.insert(0, r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\app")
import easyocr

img = cv2.imdecode(np.fromfile(
    r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\tests\lkvm_frame.png",
    dtype=np.uint8), cv2.IMREAD_COLOR)

bx, by, bw, bh = 293, 239, 101, 57   # 当前 auto 框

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
    bs, bh_ = 0.0, None
    for alias, e in idx.items():
        s = len(set(alias) & set(text)) / max(len(set(alias) | set(text)), 1)
        if s > bs:
            bs, bh_ = s, (e, alias)
    return (bh_[0], bh_[1], f"jac={bs:.2f}") if bs > 0.35 else None

reader = easyocr.Reader(['ch_sim', 'en'], gpu=True, verbose=False)
OUT = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\tests\ocr_sweep"
import os
os.makedirs(OUT, exist_ok=True)

for ext in (45, 55, 60, 75, 95):
    top = max(0, by - ext)
    crop = img[top:by + bh, bx:bx + bw]
    cv2.imencode(".png", crop)[1].tofile(os.path.join(OUT, f"e{ext}.png"))
    for scale in (3, 4, 6):
        big = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        r = reader.readtext(big, detail=1)
        toks = [(str(t).strip().replace(" ", ""), round(float(c), 2))
                for _, t, c in (r or []) if str(t).strip()]
        joined = "".join(t for t, _ in toks)
        m = match(joined)
        verdict = (f"HIT id={m[0].get('map_id')} {m[1]} {m[2]}" if m else "no-match")
        print(f"ext={ext:3d} sc={scale} {crop.shape[1]:3d}x{crop.shape[0]:3d} "
              f"toks={toks[:3]} → {verdict}")
