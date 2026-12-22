"""验证 easyocr 中文识别能力 — 生成已知测试图。"""
import cv2, numpy as np, time
from PIL import Image, ImageDraw, ImageFont
import easyocr

# 生成带中文的测试图 (用 PIL)
w, h = 400, 80
img_pil = Image.new("RGB", (w, h), (30, 30, 40))  # 深色底
draw = ImageDraw.Draw(img_pil)

# 尝试用系统中文字体
font_paths = [
    r"C:\Windows\Fonts\msyh.ttc",       # 微软雅黑
    r"C:\Windows\Fonts\simhei.ttf",     # 黑体
    r"C:\Windows\Fonts\simsun.ttc",      # 宋体
    r"C:\Windows\Fonts\simkai.ttf",      # 楷体
]
font = None
for fp in font_paths:
    if __import__("os").path.exists(fp):
        try:
            font = ImageFont.truetype(fp, 36)
            print(f"Using font: {fp}")
            break
        except: pass

if font is None:
    font = ImageFont.load_default()
    print("WARNING: using default font (no Chinese!)")

# 画一些冒险岛风格地图名
test_texts = ["彩虹岛南港", "蘑菇村", "射手村东部", "魔法密林", "废弃都市"]
y = 5
for t in test_texts[:2]:
    draw.text((15, y), t, fill=(255, 220, 80), font=font)  # 金黄色字
    y += 40

# 保存
test_path = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\tests\ocr_test_chinese.png"
img_pil.save(test_path)
print(f"Saved: {test_path}")

# 转 OpenCV BGR
img = cv2.cvtColor(np.array(img_pil), cv2.COLOR_RGB2BGR)

# OCR
reader = easyocr.Reader(['ch_sim', 'en'], gpu=True, verbose=False)
t0 = time.time()
results = reader.readtext(img, detail=1)
print(f"\nOCR done in {time.time()-t0:.2f}s, {len(results)} results:")
for bbox, text, conf in results:
    print(f"  '{text.strip()}' conf={conf:.2f}")
