"""在真实 LKVM 帧上扫描小地图画布精确边界（亮度剖面 + 颜色分析）。"""
import cv2, numpy as np, sys
sys.path.insert(0, r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\app")
import minimap_autoframe as maf

p = r"e:\w11\自动\2026-11-16\yolo-screen-detector\outputs\tests\lkvm_frame.png"
img = cv2.imdecode(np.fromfile(p, dtype=np.uint8), cv2.IMREAD_COLOR)
print("frame", img.shape)

# 区域扫描：小地图预期在 x 280~560, y 180~380
x0, x1, y0, y1 = 270, 570, 170, 400
sub = img[y0:y1, x0:x1]
g = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)

print("\n[行亮度中位，每4行采样] y_abs : med")
for i in range(0, sub.shape[0], 4):
    med = np.median(g[i])
    print(f"  {y0+i:4d} : {med:5.1f}  {'#'*int(med/6)}")
