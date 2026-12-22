"""EasyOCR 端到端测试：截图 → minimap 自动定位 → 标题栏 OCR → 匹配地图。"""
import sys, os, json, time
import cv2, numpy as np
from PIL import Image
import easyocr

sys.path.insert(0, r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\app")
from minimap_autoframe import find_inner_box

# === 1. 初始化 OCR reader ===
print(f"[{time.strftime('%H:%M:%S')}] Loading easyocr Reader (ch_sim+en, cuda) ...")
t0 = time.time()
reader = easyocr.Reader(['ch_sim', 'en'], gpu=True, verbose=False)
print(f"  OK in {time.time()-t0:.1f}s")

# === 2. 加载地图别名库 ===
MAPS_JSON = r"E:\w11\XUEXI\mxdjson\data\client\local_maps.json"
with open(MAPS_JSON, "r", encoding="utf-8") as f:
    all_maps = json.load(f)
# 构建 alias → info 索引
alias_index = {}
for entry in all_maps:
    map_id = str(entry.get("map_id", ""))
    aliases = entry.get("ocr_aliases", [])
    for a in aliases:
        alias_index[a] = entry
print(f"  Loaded {len(all_maps)} maps, {len(alias_index)} aliases")

# === 3. 测试图片列表 ===
TEST_DIR = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\build\stage\train\me_set2\images\train"
candidates = sorted([f for f in os.listdir(TEST_DIR) if f.endswith(".png") and "__" not in f])[:10]

def jaccard(a, b):
    sa, sb = set(a), set(b)
    return len(sa & sb) / max(len(sa | sb), 1)

for fname in candidates[:3]:  # 只测前3张
    fpath = os.path.join(TEST_DIR, fname)
    print(f"\n{'='*60}")
    print(f"File: {fname}")
    t0 = time.time()
    img_rgb = Image.open(fpath).convert("RGB")
    img = cv2.cvtColor(np.array(img_rgb), cv2.COLOR_RGB2BGR)
    if img is None:
        print("  FAIL cv2.imread"); continue
    H, W = img.shape[:2]
    print(f"  Size: {W}x{H}, loaded in {time.time()-t0:.3f}s")

    # 自动定位 minimap canvas (直接把整帧传进去，内部会做 ROI)
    t0 = time.time()
    box = find_inner_box(img)
    print(f"  find_inner_box: ok={box.get('ok')} xywh=({box.get('x')},{box.get('y')},{box.get('w')},{box.get('h')}) reason={box.get('reason')} time={time.time()-t0:.2f}s")

    if not box.get("ok"):
        print("  SKIP: no box found")
        continue

    bx, by, bw, bh = box["x"], box["y"], box["w"], box["h"]
    canvas = img[by:by+bh, bx:bx+bw]

    # 标题栏：canvas 顶部 ~28px
    title_h = min(32, bh // 5)
    title_bar = canvas[:title_h, :]
    print(f"  Canvas box: ({bx},{by},{bw},{bh}), title_bar={title_bar.shape}")

    # === OCR ===
    t0 = time.time()
    # 放大标题栏提高识别率
    title_big = cv2.resize(title_bar, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
    # 灰度化 + 二值化 (可选)
    gray = cv2.cvtColor(title_big, cv2.COLOR_BGR2GRAY)

    results = reader.readtext(gray, detail=1, paragraph=True)
    elapsed = time.time()-t0
    print(f"  OCR time: {elapsed:.2f}s, results={len(results)}")

    if results:
        for (bbox, text, conf) in results:
            text_clean = text.strip().replace(" ", "")
            print(f"    text='{text_clean}' conf={conf:.2f}")

            # === 匹配地图 ===
            # 1) 精确子串匹配
            matched = None
            for alias, entry in alias_index.items():
                if alias in text_clean or text_clean in alias:
                    matched = (entry, alias, "substring")
                    break

            # 2) Jaccard 模糊匹配
            if matched is None and len(text_clean) >= 2:
                best_score, best_hit = 0.0, None
                for alias, entry in alias_index.items():
                    s = jaccard(text_clean, alias)
                    if s > best_score:
                        best_score, best_hit = s, (entry, alias)
                if best_score > 0.35:
                    matched = (best_hit[0], best_hit[1], f"jaccard={best_score:.2f}")

            if matched:
                entry, alias, reason = matched
                mid = entry.get("map_id", "?")
                print(f"    ✅ MAP HIT: id={mid} alias='{alias}' reason={reason}")
                print(f"       street={entry.get('street', '')} name={entry.get('name_cn', '')}")
            else:
                print(f"    ❌ NO MAP MATCH")
    else:
        print("  OCR returned nothing")

    # 保存 debug 图
    debug_path = os.path.join(TEST_DIR, f"ocr_debug_{fname}")
    cv2.imwrite(debug_path, canvas)
    title_path = os.path.join(TEST_DIR, f"ocr_title_{fname}")
    cv2.imwrite(title_path, title_bar)
    print(f"  Saved debug: ocr_debug_*/ocr_title_*")

print("\n=== ALL TESTS DONE ===")
