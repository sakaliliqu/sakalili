"""对落盘 OCR 输入图的标题区做预处理实验，确定最佳 scale / 二值化 / 反色组合。"""
import os
import cv2, numpy as np
import easyocr

IMG = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\logs\ocr_diag\ocr_in_20261214_192910.png"
OUT = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\tests\ocr_prep"
os.makedirs(OUT, exist_ok=True)

img = cv2.imdecode(np.fromfile(IMG, dtype=np.uint8), cv2.IMREAD_COLOR)
H, W = img.shape[:2]
print(f"image: {W}x{H}")

reader = easyocr.Reader(['ch_sim', 'en'], gpu=True, verbose=False)

# 只取顶部标题区（文字被切在上沿，取 0~34）
top = img[0:34, :]
print(f"top strip: {top.shape}")

def run(name, arr):
    big = cv2.resize(arr, None, fx=6, fy=6, interpolation=cv2.INTER_CUBIC)
    r = reader.readtext(big, detail=1)
    toks = [(str(t).strip().replace(" ", ""), round(float(c), 2))
            for _, t, c in (r or []) if str(t).strip()]
    print(f"  [{name:14s}] {toks}")
    cv2.imencode(".png", big)[1].tofile(os.path.join(OUT, f"prep_{name}.png"))
    return toks

run("raw", top)
gray = cv2.cvtColor(top, cv2.COLOR_BGR2GRAY)
run("gray", cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR))
_, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
run("otsu", cv2.cvtColor(otsu, cv2.COLOR_GRAY2BGR))
inv = cv2.bitwise_not(gray)
run("invert", cv2.cvtColor(inv, cv2.COLOR_GRAY2BGR))
# 自定阈值：文字是亮字，取 150
_, th150 = cv2.threshold(gray, 150, 255, cv2.THRESH_BINARY)
run("th150", cv2.cvtColor(th150, cv2.COLOR_GRAY2BGR))
# CLAHE 增强对比
clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
run("clahe", cv2.cvtColor(clahe, cv2.COLOR_GRAY2BGR))

# 也试试更高一点的区域（0~45），看是否包含完整文字
print("\n-- taller strip 0~45 --")
top2 = img[0:45, :]
run("t45_raw", top2)
