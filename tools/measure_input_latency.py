"""实测量化输入链路延迟（脚本→串口→板子→目标机画面）。

分段：
  1) 本地：调用 SerialHidBackend.send 到写入完成（含串口打开/重连的稳定等待）
  2) 串口：每条指令字节数 × 10bit / 115200 的理论传输时间
  3) 板子→USB HID：无法在板子上直测，给出估算（USB HID 轮询 + 固件处理）
  4) 端到端：发 MR 相对移动，轮询采集卡共享内存帧，模板定位光标，
     用帧头 ts_ns（publish 时刻，同一 perf_counter 时钟）减发送时刻

输出：verify_serial_cursor/input_latency_report.json
用法：python tools/measure_input_latency.py --port COM4 --shm LocalKVM_Frame_v1
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import cv2

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import measure_um_cursor_mapping as mm  # noqa: E402 复用建模板/定位
from app.lkvm_shm import LkvmShmReader  # noqa: E402
from app.serial_input import OPEN_SETTLE_S, SerialHidBackend  # noqa: E402

OUT_DIR = os.path.join(ROOT, "verify_serial_cursor")
BAUD = 115200


def _stats(vals):
    if not vals:
        return {}
    s = sorted(vals)
    n = len(s)
    p95 = s[min(n - 1, int(round(0.95 * (n - 1))))]
    return {"n": n, "mean_ms": round(sum(s) / n, 4),
            "min_ms": round(s[0], 4), "max_ms": round(s[-1], 4),
            "p95_ms": round(p95, 4),
            "stdev_ms": round((sum((x - sum(s) / n) ** 2 for x in s) / n) ** 0.5, 4)}


def _theory_ms(line: str) -> dict:
    nbytes = len(line) + 1  # 末尾 \n
    return {"bytes": nbytes, "bits": nbytes * 10,
            "ms": round(nbytes * 10 / BAUD * 1000, 4),
            "line": line}


def _read_new(reader, last_seq, timeout=0.2):
    r = reader.read_bgr(wait_new=True, timeout=timeout, last_seq=last_seq)
    if r is None:
        return None
    seq, ts_ns, _fmt, bgr = r
    return int(seq), int(ts_ns), bgr


def _write_samples(ser, line, n):
    vals = []
    for _ in range(n):
        t0 = time.perf_counter_ns()
        ser.send(line)
        t1 = time.perf_counter_ns()
        vals.append((t1 - t0) / 1e6)
    return vals


def run(port, shm, samples, repeats):
    reader = LkvmShmReader(shm)
    report = {"port": port, "shm": shm, "baud": BAUD,
              "open_settle_s": OPEN_SETTLE_S, "samples": samples}

    # 1) 打开耗时（含 1.2s 稳定等待）——空闲重连时这段会落在首条指令关键路径上
    t0 = time.perf_counter_ns()
    ser = SerialHidBackend(port)
    open_ms = (time.perf_counter_ns() - t0) / 1e6
    report["open_ms"] = round(open_ms, 2)

    try:
        # 读一帧，建光标模板
        got = _read_new(reader, 0, 1.0)
        if got is None:
            raise SystemExit("读不到采集卡画面")
        last_seq, _ts, frame = got
        H, W = frame.shape[:2]
        report["frame_size"] = [int(W), int(H)]
        ser.move_abs(16384, 16384)
        time.sleep(0.5)
        got = _read_new(reader, last_seq, 0.5) or got
        last_seq, _ts, frame = got
        tpl, hot = mm._build_template(cv2, frame)
        if tpl is None:
            raise SystemExit("找不到白色光标箭头（目标机光标不可见/非标准箭头）")
        base, score = mm._locate(cv2, frame, tpl, (W / 2, H / 2), hot, 420, 320)
        if base is None or score < 0.5:
            raise SystemExit(f"中心定位光标失败（score={score:.2f}）")
        report["cursor_template"] = {"shape": list(tpl.shape),
                                     "score": round(float(score), 3)}

        # 2) 本地写入耗时（不同指令长度各测一组；只用幂等的 KU/移动）
        lines = [
        "S,16384,16384,0,0,0,0,0,0,0,0",
        "S,16384,16384,1,0,0,0,0,0,0,0",
        "S,16384,16384,0,0,29,0,0,0,0,0",
    ]
        report["local_write"] = {
            ln: _stats(_write_samples(ser, ln, repeats)) for ln in lines}
        report["serial_theory"] = {ln: _theory_ms(ln) for ln in lines}

        # 3)+4) 端到端：发相对移动 → 等画面里光标首次位移
        lat = []
        writes = []
        last_seq, _ts, frame = _read_new(reader, last_seq, 0.3)
        base, _ = mm._locate(cv2, frame, tpl, base, hot, 420, 320)
        for i in range(samples):
            # 用绝对 M 在中心两侧来回跳：相对 MR 在这块板子上不一定生效
            side = 1 if i % 2 == 0 else -1
            nx = max(0, min(32767, 16384 + int(150 * side / float(W) * 32767)))
            pre = _read_new(reader, last_seq, 0.3)
            if pre is not None:
                last_seq, _ts, frame = pre
                p, s = mm._locate(cv2, frame, tpl, base, hot, 460, 340)
                if p is not None and s >= 0.55:
                    base = p
            t_send = time.perf_counter_ns()
            ser.move_abs(nx, 16384)
            t_done = time.perf_counter_ns()
            writes.append((t_done - t_send) / 1e6)
            deadline = time.monotonic() + 0.5
            hit = None
            while time.monotonic() < deadline:
                fr = _read_new(reader, last_seq, 0.08)
                if fr is None:
                    continue
                last_seq, ts_ns, frame = fr
                p, s = mm._locate(cv2, frame, tpl, base, hot, 460, 340)
                if p is None or s < 0.55:
                    continue
                if abs(p[0] - base[0]) >= 8 or abs(p[1] - base[1]) >= 8:
                    hit = (ts_ns - t_send) / 1e6
                    base = p
                    break
            if hit is not None:
                lat.append(hit)
            time.sleep(0.18)  # 等光标稳定，再做下一轮

        report["e2e_move"] = _stats(lat)
        report["e2e_move_note"] = (
            "用绝对 M 在中心两侧跳变、采集帧模板定位光标；发送时刻→首个画面变化帧的 "
            "publish(ts_ns)。含串口传输+板子HID+系统+渲染+采集卡发布，按帧率离散，"
            "属可观测变化的上界")
        report["e2e_move_write_only"] = _stats(writes)
        report["hid_estimate"] = {
            "usb_poll_ms": "1 (USB HID bInterval 典型 1ms，未在板子上直测)",
            "firmware_ms": "约 0.5~2（UART 解析+立即发 HID 报，推算）",
            "note": "板子→USB 段无法直测；端到端已包含它，可用总值减去已知段做上界参考",
        }
    finally:
        try:
            ser.close()
        except Exception:
            pass
        reader.close()
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM4")
    ap.add_argument("--shm", default="LocalKVM_Frame_v1")
    ap.add_argument("--samples", type=int, default=16)
    ap.add_argument("--repeats", type=int, default=60)
    args = ap.parse_args()
    os.makedirs(OUT_DIR, exist_ok=True)
    rep = run(args.port, args.shm, args.samples, args.repeats)
    path = os.path.join(OUT_DIR, "input_latency_report.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=2)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    print("SAVED", path)


if __name__ == "__main__":
    main()
