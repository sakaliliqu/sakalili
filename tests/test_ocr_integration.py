"""集成验证：模拟 fullmap_locator 里 OCR 调用链（用全屏截图）。"""
import sys, os, json, time
import cv2, numpy as np
from PIL import Image

sys.path.insert(0, r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\app")
import minimap_autoframe as maf

# —— 准备：模拟 MainWindow 实例的 OCR 字段 ——
import types
import easyocr

alias_json = r"E:\w11\XUEXI\mxdjson\data\client\local_maps.json"
with open(alias_json, encoding="utf-8") as f:
    all_maps = json.load(f)

# 构建一个 fake self
fake = types.SimpleNamespace(
    _ocr_reader=easyocr.Reader(['ch_sim','en'], gpu=True, verbose=False),
    _ocr_alias_index=None,
    _ocr_map_id=None,
    _ocr_map_name="",
    _ocr_checked_at=0.0,
    _ocr_last_error="",
    _log_script=print,
)
print(f"Reader ready")

# —— 加载 alias index ——
idx = {}
for e in all_maps:
    for a in (e.get("ocr_aliases") or []):
        if a: idx[a] = e
fake._ocr_alias_index = idx
print(f"Alias index: {len(idx)} entries\n")

# —— 挑张最大的截图测试 ——
TEST_DIR = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\build\stage\train\me_set2\images\train"
files = sorted([f for f in os.listdir(TEST_DIR) if f.endswith(".png") and "__" not in f and "副本" not in f])

OCR_TITLE_EXTEND_UP = 35
OCR_RECHECK_S = 0.0  # 测试中不限频

def ocr_map_title(frame, auto_box):
    bx, by, bw, bh = (int(v) for v in auto_box)
    ext_top = max(0, by - OCR_TITLE_EXTEND_UP)
    crop = frame[ext_top:by + bh, bx:bx + bw]
    big = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
    r = fake._ocr_reader.readtext(big, detail=1)
    texts = [str(t).strip().replace(" ", "") for _, t, _ in (r or [])]
    return "".join(t for t in texts if t) or None

def ocr_match(text):
    if not text or len(text) < 2: return None
    for alias, entry in idx.items():
        if alias in text or text in alias:
            return (entry, alias, "substring")
    best_s, best_hit = 0.0, None
    for alias, entry in idx.items():
        s = len(set(alias) & set(text)) / max(len(set(alias) | set(text)), 1)
        if s > best_s: best_s, best_hit = s, (entry, alias)
    if best_s > 0.35:
        return (best_hit[0], best_hit[1], f"jaccard={best_s:.2f}")
    return None

print(f"{'File':42s} {'Size':>10s} {'Canvas':>14s} {'OCR文本':<22s} {'匹配'}")
print("-" * 100)

hit = miss = no_ocr = 0
for fname in files[:15]:
    fpath = os.path.join(TEST_DIR, fname)
    img = cv2.cvtColor(np.array(Image.open(fpath).convert("RGB")), cv2.COLOR_RGB2BGR)
    box = maf.find_inner_box(img)
    if not box.get("ok"):
        print(f"{fname:42s} {img.shape[1]}x{img.shape[0]:<8s} {'no_box':>14s}")
        continue
    auto = [box['x'], box['y'], box['w'], box['h']]
    text = ocr_map_title(img, auto)
    if not text:
        no_ocr += 1
        print(f"{fname:42s} {img.shape[1]}x{img.shape[0]:<8s} {auto[2]}x{auto[3]:<10s} {'(empty)':<22s} —")
        continue
    matched = ocr_match(text)
    canvas_s = f"{auto[2]}x{auto[3]}"
    if matched:
        entry, alias, reason = matched
        mid = entry.get("map_id", "?")
        name = entry.get("name_cn", "")
        street = entry.get("street", "")
        print(f"{fname:42s} {img.shape[1]}x{img.shape[0]:<8s} {canvas_s:<14s} '{text[:20]:<20s}' ✅ id={mid}「{street}{name}」({reason})")
        hit += 1
    else:
        miss += 1
        print(f"{fname:42s} {img.shape[1]}x{img.shape[0]:8d} {canvas_s:<14s} '{text[:20]:<20s}' ❌ no match")

print(f"\n统计: hit={hit} miss={miss} no_text={no_ocr}")
