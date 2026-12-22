"""最小化 easyocr 初始化测试 — 会自动下载 craft + chinese_sim 模型。"""
import sys, os, time
print(f"[{time.strftime('%H:%M:%S')}] start easyocr init ...")
import easyocr
print(f"[{time.strftime('%H:%M:%S')}] easyocr imported, version={easyocr.__version__}")

# 强制中文简体 + 英文（备用）。first_call 会触发模型下载。
reader = easyocr.Reader(['ch_sim', 'en'], gpu=True, verbose=True)
print(f"[{time.strftime('%H:%M:%S')}] Reader ready. model_path={os.path.expanduser('~/.EasyOCR/model/')}")

# 打印模型缓存
model_dir = os.path.expanduser('~/.EasyOCR/model')
for f in os.listdir(model_dir):
    fp = os.path.join(model_dir, f)
    sz = os.path.getsize(fp) / (1024*1024)
    print(f"  model file: {f}  {sz:.1f} MB")

# 最小测试：用空白 numpy 数组跑一下
import numpy as np
dummy = np.zeros((50, 200, 3), dtype=np.uint8)
result = reader.readtext(dummy)
print(f"[{time.strftime('%H:%M:%S')}] dummy readtext OK, result={result}")
print("ALL DONE")
