#!/usr/bin/env python3
"""YOLO 屏幕区域识别 + 键鼠自动化原型 —— 程序入口。

运行:
    python main.py                       # 源码运行
    YoloScreenDetector.exe               # 打包后双击运行

打包（PyInstaller onedir）后，本文件还负责两个内部模式，正常双击不会走到：
    --script-host <脚本> <父PID>         脚本子进程（替代 python -m app.script_host）
    --selftest                          打包后的离屏自检，结果写 logs/selftest.log
"""

from __future__ import annotations

import os
import sys
import traceback

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

FROZEN = bool(getattr(sys, "frozen", False))


def _fail(message: str) -> int:
    print(message)
    return 1


def _run_internal_mode(argv: list[str]) -> int | None:
    """exe 自身承担的子任务；不是内部模式时返回 None。"""
    if "--script-host" in argv:
        from app.script_host import main as host_main

        return host_main([sys.executable, *argv[argv.index("--script-host") + 1:]])
    if "--selftest" in argv:
        from app.selftest import run

        return run()
    return None


def _redirect_output() -> None:
    """windowed 打包没有控制台，stdout/stderr 可能为 None。

    改成写 exe 旁边的 logs/app.log，既不会让 print 抛异常，也方便用户回报问题。
    """
    if not FROZEN:
        return
    if sys.stdout is not None and sys.stderr is not None:
        return
    target = None
    try:
        log_dir = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "app.log")
        # 新文件带 BOM：别的机器用记事本/Excel 直接打开也不会按本地 ANSI 解成乱码；
        # 追加时不重复写 BOM。
        encoding = "utf-8" if os.path.exists(log_path) else "utf-8-sig"
        target = open(log_path, "a", encoding=encoding, buffering=1)
    except Exception:
        try:
            target = open(os.devnull, "w", encoding="utf-8")
        except Exception:
            return
    if sys.stdout is None:
        sys.stdout = target
    if sys.stderr is None:
        sys.stderr = target


def _register_console_ctrl_handler(cleanup_fn) -> None:
    """S4: 注册 Windows SetConsoleCtrlHandler，控制台关闭时立刻释放主进程串口键鼠。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def _handler(_ctrl_type: int) -> bool:
            try:
                cleanup_fn()
            except Exception:
                pass
            return False

        cb = handler_type(_handler)
        if kernel32.SetConsoleCtrlHandler(cb, True):
            # 持有引用避免被 GC 回收导致 ctypes 回调崩溃
            globals()["_MAIN_CONSOLE_CTRL_CB"] = cb
    except Exception:
        pass


def main() -> int:
    internal = _run_internal_mode(sys.argv[1:])
    if internal is not None:
        return internal

    # H8: 限制 OpenCV 内部线程池，避免与 YOLO / OCR 线程争抢 CPU 导致 GUI 卡顿
    try:
        import cv2
        cv2.setNumThreads(1)
    except Exception:
        pass

    _redirect_output()
    if FROZEN:
        # 打包后没有交互式绘图需求，固定 Agg，避免 matplotlib 去加载 Qt 后端
        os.environ.setdefault("MPLBACKEND", "Agg")

    try:
        from PySide6.QtWidgets import QApplication
    except ImportError as exc:
        return _fail(
            "缺少 PySide6，界面无法启动。\n"
            f"原始错误: {exc}\n\n"
            "请先安装依赖：\n"
            "    pip install -r requirements.txt\n"
            "或使用国内镜像：\n"
            "    pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple"
        )

    from app.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("YOLO Screen Detector")

    def _excepthook(exc_type, exc_value, exc_tb):
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        print(text, file=sys.stderr)

    sys.excepthook = _excepthook

    window = MainWindow()

    from app.input_api import PhysicalOutputLost

    def _on_console_close() -> None:
        try:
            window.script_runner.stop(wait=0.5)
        except (Exception, PhysicalOutputLost):
            pass
        try:
            window.core.release_all()
        except (Exception, PhysicalOutputLost):
            pass
        try:
            window.core.close()
        except (Exception, PhysicalOutputLost):
            pass

    _register_console_ctrl_handler(_on_console_close)
    _sig_timer = None
    try:
        import signal as _sig
        from PySide6.QtCore import QTimer

        def _on_main_signal(_signum, _frame):
            # P1-H2: 严禁在 Qt 事件循环 C++ slot 边界抛 SystemExit，避免触发 qFatal/abort 跳过 closeEvent
            _on_console_close()
            try:
                window.close()
            except Exception:
                pass
            try:
                app.quit()
            except Exception:
                pass

        for _sname in ("SIGINT", "SIGTERM", "SIGBREAK"):
            _s = getattr(_sig, _sname, None)
            if _s is not None:
                try:
                    _sig.signal(_s, _on_main_signal)
                except (OSError, ValueError, RuntimeError):
                    pass
        # 定期唤醒 Python 解释器处理待决信号（Qt 事件循环纯 C++ 阻塞时不会主动轮询信号）
        _sig_timer = QTimer()
        _sig_timer.setInterval(500)
        _sig_timer.timeout.connect(lambda: None)
        _sig_timer.start()
    except Exception:
        pass
    window.showMaximized()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
