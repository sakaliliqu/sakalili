# -*- coding: utf-8 -*-
"""demo_follow_me 語意模組：設定載入、參數解析、狀態管理與日誌輔助。"""


def _realme_star_make_tpl(w=15, h=11):
    """生成合成五角星二值模板（與實测星形约 15x11 一致）。"""
    if not _IMAGING_OK:
        return None
    S = 8
    canvas = np.zeros((h * S, w * S), np.uint8)
    cx, cy = w * S / 2.0, h * S / 2.0
    rad_out = min(w, h) * S * 0.5
    rad_in = rad_out * 0.45
    pts = []
    for i in range(10):
        ang = -np.pi / 2 + i * np.pi / 5
        rad = rad_out if i % 2 == 0 else rad_in
        pts.append((cx + rad * np.cos(ang), cy + rad * np.sin(ang)))
    cv2.fillPoly(canvas, [np.array(pts, np.int32)], 255)
    return cv2.resize(canvas, (w, h), interpolation=cv2.INTER_AREA)
