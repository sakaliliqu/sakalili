"""裁一次远端光标模板（Moonlight 窗口帧坐标，含标题栏）。

用法：
  python ugp1_cursor_tpl_build.py --frame 抓好的全帧.png --tip 688 277
  python ugp1_cursor_tpl_build.py --tip 688 277        # 现抓一帧再裁
产物：outputs/tools/cursor_tpl_1480.json（base64 PNG + 热点 + 尺寸）
"""
import argparse
import base64
import json
import os
import sys
import time

import cv2

sys.path.insert(0, r"E:\w11\自动\2026-11-16\yolo-screen-detector\outputs")

OUT_DIR = r"E:\w11\自动\2026-11-16\yolo-screen-detector\outputs\tools"
TMP_DIR = r"C:\Users\admin\AppData\Local\Temp\ugp1_align"


def grab_window_frame() -> "cv2.Mat":
    import app.window_capture as wc
    from windows_capture import WindowsCapture

    wins = [w for w in wc.list_windows() if "moonlight" in w["title"].lower()]
    if not wins:
        raise SystemExit("未找到 Moonlight 窗口")
    latest = {}
    seq = {"n": 0}
    cap = WindowsCapture(cursor_capture=False, window_hwnd=wins[0]["hwnd"])

    @cap.event
    def on_frame_arrived(frame, control):
        latest["img"] = frame.frame_buffer.copy()
        seq["n"] += 1

    @cap.event
    def on_closed():
        pass

    ctrl = cap.start_free_threaded()
    t0 = time.time()
    while seq["n"] < 4 and time.time() - t0 < 5:
        time.sleep(0.03)
    img = latest["img"][:, :, :3].copy()
    ctrl.stop()
    ctrl.wait()
    return img


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--frame", default="", help="已保存的窗口全帧 PNG；不给则现抓")
    ap.add_argument("--tip", nargs=2, type=int, metavar=("X", "Y"),
                    help="光标尖端在窗口帧里的坐标")
    args = ap.parse_args()
    if not args.tip:
        raise SystemExit("必须给 --tip X Y（尖端在窗口帧中的像素坐标）")
    tip = (int(args.tip[0]), int(args.tip[1]))
    img = cv2.imread(args.frame) if args.frame else grab_window_frame()
    if img is None:
        raise SystemExit("读取整帧失败")
    print("frame", img.shape)

    x0, y0 = tip[0] - 2, tip[1] - 2
    x1, y1 = tip[0] + 17, tip[1] + 25
    tpl = img[y0:y1, x0:x1].copy()
    hot = (tip[0] - x0, tip[1] - y0)
    res = cv2.matchTemplate(img, tpl, cv2.TM_CCOEFF_NORMED)
    _, mx, _, ml = cv2.minMaxLoc(res)
    print("tpl", tpl.shape, "crop", (x0, y0, x1, y1), "hot", hot)
    print("self match", round(float(mx), 4), "at", ml,
          "tip", (ml[0] + hot[0], ml[1] + hot[1]))

    os.makedirs(TMP_DIR, exist_ok=True)
    ok, buf = cv2.imencode(".png", tpl)
    meta = {"hot": list(hot), "size": [int(tpl.shape[1]), int(tpl.shape[0])],
            "source": "window_frame", "tip_at_build": list(tip),
            "png_base64": base64.b64encode(buf.tobytes()).decode("ascii")}
    path = os.path.join(OUT_DIR, "cursor_tpl_1480.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False)
    cv2.imwrite(os.path.join(TMP_DIR, "cursor_tpl_zoom.png"),
                cv2.resize(tpl, None, fx=10, fy=10, interpolation=cv2.INTER_NEAREST))
    print("saved", path)


if __name__ == "__main__":
    main()
