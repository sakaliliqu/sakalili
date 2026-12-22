"""扫 OCR_TITLE_EXTEND_UP 最佳值：用真实全屏帧按不同向上扩展量裁剪并 OCR。"""
import sys, os, json
import cv2, numpy as np

sys.path.insert(0, r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\app")
import easyocr

FRAME = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\logs\minimap_diag\fullmap_lost_20261214_144848.png"
ALIAS_JSON = r"E:\w11\XUEXI\mxdjson\data\client\local_maps.json"
OUT_DIR = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\tests\ocr_extend_sweep"
os.makedirs(OUT_DIR, exist_ok=True)

img = cv2.imdecode(np.fromfile(FRAME, dtype=np.uint8), cv2.IMREAD_COLOR)
H, W = img.shape[:2]
print(f"Frame: {W}x{H}")

# 用实测的稳定框（避免诊断图红线干扰 find_inner_box）
bx, by, bw, bh = 283, 239, 210, 134
print(f"canvas box (实测): x={bx} y={by} w={bw} h={bh}")

with open(ALIAS_JSON, encoding="utf-8") as f:
    all_maps = json.load(f)
idx = {}
for e in all_maps:
    for a in (e.get("ocr_aliases") or []):
        if a:
            idx[a] = e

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

reader = easyocr.Reader(['ch_sim', 'en'], gpu=True, verbose=False)

for ext in (35, 45, 55, 60, 70, 80, 95):
    top = max(0, by - ext)
    crop = img[top:by + bh, bx:bx + bw]
    cv2.imencode(".png", crop)[1].tofile(os.path.join(OUT_DIR, f"ext_{ext:03d}.png"))
    best = None
    for scale in (3, 4):
        big = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        r = reader.readtext(big, detail=1)
        toks = [(str(t).strip().replace(" ", ""), round(float(c), 2))
                for _, t, c in (r or []) if str(t).strip()]
        joined = "".join(t for t, _ in toks)
        m = match(joined)
        if m:
            entry, alias, reason = m
            best = (ext, scale, toks, f"HIT id={entry.get('map_id')} alias={alias} {reason}")
            break
        if best is None:
            best = (ext, scale, toks, "no-match")
    ext_, scale, toks, verdict = best
    print(f"ext={ext_:3d} scale={scale} crop={crop.shape[1]}x{crop.shape[0]} tokens={toks} → {verdict}")
