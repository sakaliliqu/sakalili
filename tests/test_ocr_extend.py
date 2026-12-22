"""验证：minimap canvas 向上扩展，包含标题栏。"""
import os, cv2, numpy as np, time, json
from PIL import Image
import easyocr

sys_path = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\app"
import sys; sys.path.insert(0, sys_path)
from minimap_autoframe import find_inner_box

reader = easyocr.Reader(['ch_sim', 'en'], gpu=True, verbose=False)

# 加载地图别名库
with open(r"E:\w11\XUEXI\mxdjson\data\client\local_maps.json", encoding="utf-8") as f:
    all_maps = json.load(f)
alias_index = {}
for entry in all_maps:
    for a in entry.get("ocr_aliases", []):
        alias_index[a] = entry

def jaccard(a, b):
    return len(set(a) & set(b)) / max(len(set(a) | set(b)), 1)

TEST_DIR = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\build\stage\train\me_set2\images\train"
# 找张最大的截图
files = sorted([f for f in os.listdir(TEST_DIR) if f.endswith(".png") and "__" not in f and "副本" not in f])

results_summary = []

for fname in files[:12]:
    fpath = os.path.join(TEST_DIR, fname)
    img = cv2.cvtColor(np.array(Image.open(fpath).convert("RGB")), cv2.COLOR_RGB2BGR)
    H, W = img.shape[:2]
    box = find_inner_box(img)
    if not box.get("ok"): continue

    bx, by, bw, bh = box['x'], box['y'], box['w'], box['h']

    # 扩展框：标题栏在 canvas 上方约 28px
    extend_up = 30
    ny = max(0, by - extend_up)
    nbox = img[ny:by+bh, bx:bx+bw]

    # 同时保留原 canvas 做对比
    canvas = img[by:by+bh, bx:bx+bw]

    # OCR: 扩展版 vs 原版
    r_ext = reader.readtext(nbox, detail=1)
    r_can = reader.readtext(canvas, detail=1)

    texts_ext = [t.strip().replace(" ","") for _,t,_ in r_ext if t.strip()]
    texts_can = [t.strip().replace(" ","") for _,t,_ in r_can if t.strip()]

    hit_ext = None
    for tx in texts_ext:
        for alias, entry in alias_index.items():
            if alias in tx or tx in alias:
                hit_ext = (tx, alias, entry.get("map_id"), entry.get("name_cn")); break
        if hit_ext: break
    if not hit_ext and texts_ext:
        for tx in texts_ext:
            best_s, best_a = 0.0, None
            for alias, entry in alias_index.items():
                s = jaccard(tx, alias)
                if s > best_s: best_s, best_a = s, (alias, entry)
            if best_s > 0.35:
                hit_ext = (tx, best_a[0], best_a[1].get("map_id"), best_a[1].get("name_cn")); break

    mark = "✅" if hit_ext else ("⚪" if texts_ext else "❌")
    print(f"{mark} {fname:40s} img={W}x{H} canvas={bw}x{bh} | ext_texts={texts_ext} can_texts={texts_can} | hit={hit_ext}")
    results_summary.append(hit_ext)

print(f"\n总结: {sum(1 for h in results_summary if h)}/{len(results_summary)} 张命中")
