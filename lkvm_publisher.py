"""LKVM v1 发布端（独立程序）：采集卡画面 → 共享内存。

主程序只负责读取；本程序单独运行、单独关闭。写入协议复用 app/lkvm_shm.py。

发布循环在独立线程里按采集卡实际帧率运行（不再限制 30fps），界面线程只刷新
状态（帧率、尺寸、格式、名称、各段耗时）。

启动：
    双击 outputs\\run_lkvm_publisher.bat，或：
    ..\\work\\.venv\\Scripts\\python.exe lkvm_publisher.py
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_VENV_PY = os.path.abspath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "work", ".venv",
    "Scripts", "python.exe"))
_BAT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "run_lkvm_publisher.bat")


def _missing_dependency(exc: ModuleNotFoundError) -> int:
    name = exc.name or str(exc)
    print("=" * 68)
    print(f"无法启动 LKVM 发布端：当前 Python 解释器缺少依赖 {name}。")
    print("请使用项目虚拟环境的解释器，或直接双击：")
    print(f"  {_BAT}")
    print("等价命令：")
    print(f"  \"{_VENV_PY}\" \"{os.path.abspath(__file__)}\"")
    print("=" * 68)
    return 1


try:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import (QApplication, QFormLayout, QHBoxLayout,
                                   QLabel, QLineEdit, QMainWindow,
                                   QPlainTextEdit, QPushButton, QVBoxLayout,
                                   QWidget)
except ModuleNotFoundError as exc:
    raise SystemExit(_missing_dependency(exc))

try:
    from app.camera_capture import CameraCapturer
    from app.lkvm_shm import LkvmShmWriter
except ModuleNotFoundError as exc:
    raise SystemExit(_missing_dependency(exc))

DEFAULT_NAME = "LocalKVM_Frame_v1"
STATUS_INTERVAL_MS = 500


def _lower_thread_priority() -> None:
    """发布线程降到 BELOW_NORMAL，避免和前台的界面/识别程序抢 CPU。"""
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentThread.restype = ctypes.c_void_p
        k32.SetThreadPriority.argtypes = (ctypes.c_void_p, ctypes.c_int)
        k32.SetThreadPriority.restype = ctypes.c_int
        k32.SetThreadPriority(k32.GetCurrentThread(), -1)  # THREAD_PRIORITY_BELOW_NORMAL
    except Exception:
        pass


class PublisherWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("LKVM 发布端（采集卡 → 共享内存）")
        self.resize(660, 460)
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._stats_lock = threading.Lock()
        self._stats: dict = {}
        self._error_logged = False
        self._last_state = ""
        self._last_note = ""

        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        form = QFormLayout()
        self.name_edit = QLineEdit(DEFAULT_NAME)
        self.name_edit.setToolTip("不要加 Global\\ 前缀")
        self.state_label = QLabel("状态：已停止")
        self.fps_label = QLabel("帧率：—（实际发布速率）")
        self.size_label = QLabel("尺寸：—")
        self.fmt_label = QLabel("格式：BGR")
        self.shm_label = QLabel("共享内存：—")
        self.cost_label = QLabel("耗时：—")
        form.addRow("共享内存名称", self.name_edit)
        form.addRow(self.state_label)
        form.addRow(self.fps_label)
        form.addRow(self.size_label)
        form.addRow(self.fmt_label)
        form.addRow(self.shm_label)
        form.addRow(self.cost_label)
        layout.addLayout(form)

        row = QHBoxLayout()
        self.btn_start = QPushButton("启动发布")
        self.btn_stop = QPushButton("停止发布")
        self.btn_stop.setEnabled(False)
        self.btn_start.clicked.connect(self._start)
        self.btn_stop.clicked.connect(self._stop)
        row.addWidget(self.btn_start)
        row.addWidget(self.btn_stop)
        row.addStretch(1)
        layout.addLayout(row)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        layout.addWidget(self.log_view, 1)

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(STATUS_INTERVAL_MS)
        self._status_timer.timeout.connect(self._refresh_status)

    def _log(self, text: str) -> None:
        self.log_view.appendPlainText(f"[{time.strftime('%H:%M:%S')}] {text}")

    def _set_stats(self, st: dict) -> None:
        with self._stats_lock:
            self._stats = dict(st)

    def _start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        name = self.name_edit.text().strip() or DEFAULT_NAME
        self._stop_event.clear()
        self._stats = {}
        self._error_logged = False
        self._last_state = ""
        self._last_note = ""
        self.name_edit.setEnabled(False)
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.state_label.setText("状态：启动中…")
        self.shm_label.setText(f"共享内存：{name}")
        self._thread = threading.Thread(target=self._run, args=(name,), daemon=True)
        self._thread.start()
        self._status_timer.start()
        self._log(f"启动发布：{name}")

    def _run(self, name: str) -> None:
        _lower_thread_priority()
        cap: CameraCapturer | None = None
        writer: LkvmShmWriter | None = None
        st = {"state": "starting", "error": "", "fps": 0.0, "grab_ms": 0.0,
              "conv_ms": 0.0, "pub_ms": 0.0, "width": 0, "height": 0,
              "name": name, "seq": 0, "note": ""}
        self._set_stats(st)
        try:
            cap = CameraCapturer()
            info = cap.info() if hasattr(cap, "info") else {}
            if info:
                st["width"] = int(info.get("width", 0) or 0)
                st["height"] = int(info.get("height", 0) or 0)
            self._set_stats(dict(st))
            frames = 0
            acc = [0.0, 0.0, 0.0]
            fps_at = time.monotonic()
            seq = 0
            zero_since = None
            reopened = False
            while not self._stop_event.is_set():
                t0 = time.perf_counter()
                # 直接取原生 BGR，省掉「翻 RGB 再转回 BGR」两次全帧转换
                frame = cap.grab_bgr()
                t1 = time.perf_counter()
                if frame is None:
                    time.sleep(0.001)
                    continue
                if frame.ndim != 3 or frame.shape[2] < 3:
                    continue
                h, w = frame.shape[:2]
                # 全黑帧保护：旧采集会话可能停在全 0，自动重开一次并明确告警
                # 抽样判断即可，避免每帧扫整幅图
                if int(frame[::8, ::8].max()) == 0:
                    now_mono = time.monotonic()
                    if zero_since is None:
                        zero_since = now_mono
                    dark = now_mono - zero_since
                    if dark > 1.5 and not reopened:
                        reopened = True
                        st["note"] = "采集卡连续 1.5 秒输出全黑帧，已重开采集卡一次"
                        self._set_stats(dict(st))
                        try:
                            cap.close()
                        except Exception:
                            pass
                        time.sleep(0.3)
                        cap = CameraCapturer()
                        zero_since = time.monotonic()
                        continue
                    if dark > 4.0:
                        st["note"] = ("采集卡仍输出全黑帧：请检查 HDMI 信号源/线缆，"
                                      "或采集卡是否被其它程序占用")
                        self._set_stats(dict(st))
                        zero_since = None
                elif st.get("note"):
                    st["note"] = ""
                    self._set_stats(dict(st))
                    zero_since = None
                    reopened = False
                if writer is None:
                    writer = LkvmShmWriter(name, max(1920, int(w)),
                                           max(1080, int(h)))
                    st.update(state="running", name=writer.name)
                    self._set_stats(dict(st))
                # 帧已是原生 BGR（grab_bgr），无需再做色彩转换
                bgr = frame if frame.shape[2] == 3 else frame[:, :, :3]
                t2 = time.perf_counter()
                seq = writer.publish_bgr(bgr)
                t3 = time.perf_counter()
                acc[0] += t1 - t0
                acc[1] += t2 - t1
                acc[2] += t3 - t2
                frames += 1
                now = time.monotonic()
                if now - fps_at >= 1.0:
                    st.update(
                        fps=frames / (now - fps_at),
                        grab_ms=acc[0] * 1000.0 / frames,
                        conv_ms=acc[1] * 1000.0 / frames,
                        pub_ms=acc[2] * 1000.0 / frames,
                        width=w, height=h, seq=seq)
                    self._set_stats(dict(st))
                    frames = 0
                    acc = [0.0, 0.0, 0.0]
                    fps_at = now
        except Exception as exc:
            st.update(state="error", error=str(exc))
            self._set_stats(dict(st))
        finally:
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
            if cap is not None:
                try:
                    cap.close()
                except Exception:
                    pass
            st.update(state="stopped")
            self._set_stats(dict(st))

    def _refresh_status(self) -> None:
        with self._stats_lock:
            st = dict(self._stats)
        if not st:
            return
        state = st.get("state")
        note = st.get("note", "")
        if note and note != self._last_note:
            self._log(note)
        self._last_note = note
        if state == "error":
            if not self._error_logged:
                self._error_logged = True
                self._log(f"发布失败：{st.get('error')}")
            self._stop()
            self.state_label.setText("状态：已停止（错误）")
            return
        if state == "stopped":
            if self._thread is not None:
                self._stop()
            self.state_label.setText("状态：已停止")
            return
        if state == "starting":
            self.state_label.setText("状态：等待采集卡首帧…")
            return
        if state == "running":
            self.state_label.setText("状态：发布中")
            self.fps_label.setText(f"帧率：{st.get('fps', 0.0):.1f} fps（实际发布）")
            self.size_label.setText(f"尺寸：{st.get('width', 0)}×{st.get('height', 0)}")
            self.fmt_label.setText("格式：BGR")
            self.shm_label.setText(f"共享内存：{st.get('name', '')}")
            self.cost_label.setText(
                f"耗时：取帧 {st.get('grab_ms', 0.0):.1f} ms · "
                f"转换 {st.get('conv_ms', 0.0):.2f} ms · "
                f"写共享内存 {st.get('pub_ms', 0.0):.2f} ms")
            if self._last_state != "running":
                self._log(f"开始发布到 {st.get('name')}"
                          f"（{st.get('width')}×{st.get('height')} BGR）")
            self._last_state = "running"

    def _stop(self) -> None:
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._thread = None
        self._status_timer.stop()
        self.name_edit.setEnabled(True)
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        if not self.state_label.text().startswith("状态：已停止（错误"):
            self.state_label.setText("状态：已停止")
        self.fps_label.setText("帧率：—（实际发布速率）")
        self.size_label.setText("尺寸：—")
        self.cost_label.setText("耗时：—")
        self.shm_label.setText("共享内存：—")
        self._last_state = ""

    def closeEvent(self, event) -> None:
        self._stop()
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    win = PublisherWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
