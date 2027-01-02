"""UGP1 接收端桥接：后台连接、解密、按输入后端执行 MOVE/CLICK。

只使用本机命名管道，不涉及任何 TCP/UDP。协议实现见 ``app.ugp1``。
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import threading
import time
from ctypes import wintypes
from typing import Any

from PySide6.QtCore import QObject, Signal

from .coords import screen_point_to_abs
from .input_api import InputCore
from .paths import app_dir
from .ugp1 import (AuthError, MSG_ENCRYPTED_DATA, MSG_HEARTBEAT,
                   SecureIpcClient, SecureIpcError)

UM_STATE_NAME = "um_state.json"

_user32 = ctypes.WinDLL("user32", use_last_error=True)


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


_user32.ClientToScreen.argtypes = (wintypes.HWND, ctypes.POINTER(_POINT))
_user32.ClientToScreen.restype = wintypes.BOOL


def valid_token(token_hex: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-fA-F]{64}", str(token_hex or "").strip()))


def classify_connect_error(exc: Exception, stage: str) -> str:
    """把异常翻成界面能直接显示的一步失败原因（不猜测、不吞细节）。"""
    msg = str(exc)
    if isinstance(exc, AuthError):
        if "HELLO MAC" in msg:
            return "s_mac 不匹配（配对密钥不对，或对方不是目标服务端）"
        if "FINISH" in msg:
            return "finish_mac 不匹配（会话确认失败）"
        if "AES-GCM" in msg or "decrypt" in msg.lower():
            return f"读帧解密失败（GCM Tag 不匹配）：{msg}"
        return f"握手失败：{msg}"
    if isinstance(exc, SecureIpcError):
        if ("Read frame timed out" in msg or "ReadFile timed out" in msg
                or "WriteFile timed out" in msg):
            return ("握手超时（服务端 0.5s 内未完成）"
                    if stage == "connect" else
                    "读帧超时（握手成功但等待窗口内没有帧）")
        if "Named pipe connection timed out" in msg:
            if "winerror 2" in msg or "winerror 3" in msg:
                return "管道不存在（未开启安全加密对外输出，或密钥派生的管道名不匹配）"
            if "winerror 231" in msg:
                return "建连超时（管道实例都忙，已有接收端占用）"
            return "建连超时（2.5s 内没有连上）"
        if "Replay detected" in msg:
            return "读帧失败：seq 未递增（重放保护触发）"
        if "Unexpected message type" in msg:
            return f"读帧失败：非预期消息类型（{msg}）"
        return f"{'建连' if stage == 'connect' else '读帧'}失败：{msg}"
    return f"{type(exc).__name__}: {msg}"


_UM_CFG_CACHE: dict = {}
_UM_CFG_AT = 0.0
_UM_CFG_TTL_S = 10.0


def _human_mouse_cfg() -> dict:
    """读 key_config 的 um_* 鼠标增强开关（10s 缓存，避免每帧读文件）。"""
    global _UM_CFG_AT, _UM_CFG_CACHE
    now = time.monotonic()
    if now - _UM_CFG_AT >= _UM_CFG_TTL_S:
        try:
            from .key_config import load_key_config
            _UM_CFG_CACHE = load_key_config()
        except Exception:
            _UM_CFG_CACHE = {}
        _UM_CFG_AT = now
    return _UM_CFG_CACHE


def _um_float(cfg: dict, key: str, default: float) -> float:
    try:
        val = float(cfg.get(key))
        return val if math.isfinite(val) else float(default)
    except (TypeError, ValueError):
        return float(default)


def resolve_screen_point(payload: dict[str, Any]) -> tuple[int, int] | None:
    """取目标点：优先 screen_point（本机桌面绝对坐标）。

    UnifiedMonitor 已把 screen_point 换算成本机 Moonlight 窗口内的位置，
    因此正常情况下直接使用，不再做跨机/窗口换算。只有 screen_point 缺失时，
    才退回 target_hwnd + client_point 的本机 ClientToScreen。
    """
    spt = payload.get("screen_point")
    if isinstance(spt, (list, tuple)) and len(spt) >= 2:
        try:
            fx, fy = float(spt[0]), float(spt[1])
            if math.isfinite(fx) and math.isfinite(fy):
                return int(round(fx)), int(round(fy))
        except (TypeError, ValueError, OverflowError):
            pass
    hwnd = 0
    try:
        hwnd = int(payload.get("target_hwnd") or 0)
    except (TypeError, ValueError):
        hwnd = 0
    cpt = payload.get("client_point")
    if hwnd > 0 and isinstance(cpt, (list, tuple)) and len(cpt) >= 2:
        try:
            cx, cy = float(cpt[0]), float(cpt[1])
            if math.isfinite(cx) and math.isfinite(cy):
                pt = _POINT(int(round(cx)), int(round(cy)))
                if _user32.ClientToScreen(wintypes.HWND(hwnd), ctypes.byref(pt)):
                    return int(pt.x), int(pt.y)
        except Exception:
            pass
    return None


# 屏幕点 -> 串口绝对坐标的换算统一在 app.coords.screen_point_to_abs，
# 主程序转发与脚本路径共用同一份实现。


# --------------------------------------------------------------------------- #
# 小游戏点击预热
# --------------------------------------------------------------------------- #
# 默认空白点：Moonlight 窗口客户区像素（左上角原点）。位于图形舞台上方正中，
# 远离真假图形/按钮；识别到图形或对话框时可自动避让到窗口内其他空白处。
PREWARM_DEFAULT_CLIENT = (740, 100)
PREWARM_EDGE_MARGIN = 8        # 距窗口边缘的留白（像素）
PREWARM_BOX_MARGIN = 12        # 距图形/按钮/对话框外框的留白（像素）
PREWARM_SHAPE_HALF = 48        # 只有 shape_track 中心点时，按这个半径当作图形区域
PREWARM_FALLBACK_GAIN = 5.0    # 增益未标定（≈1.0）时预热位移的保守估计：只欠不过
PREWARM_ROUND_LIMIT = 256      # 已预热局号记录的容量上限


# --------------------------------------------------------------------------- #
# 远端光标分段发送（2026-11-30 生产路径实测，20ms 间隔，单位：帧像素/输入像素）
# --------------------------------------------------------------------------- #
# 按生产路径（Moonlight SDL_PushEvent，20ms 连发）实测每次事件的真实帧位移：
#   输入 1px  → 1.20px
#   输入 3px  → 4.53px（1.51×）
#   输入 5px  → 8.90px（1.78×）
#   输入 10px → 22.92px（2.29×）
# 小步（1~2px，小游戏逐帧最常见）的真实增益只有 1.2，比单次标定的 1.54 低 ~28%；
# 旧表按 1.54 估模型会以为走多了，实际每帧少走 ~0.3px，几十秒就拉开上百像素。
MOUSE_STEP_MAX_IN = 10.0
MOUSE_STEP_CAL = ((1.0, 1.20), (3.0, 4.53), (5.0, 8.90), (10.0, 22.92))
# 两次相对位移的最小间隔。实测 0ms 连发会被 Moonlight/远端指针加速到
# 40.6px/事件（3ms 和 20ms 都是 23.0px/事件），排空积压帧时必须保持间隔。
MOUSE_SEND_MIN_GAP_S = 0.004

# 画面实测光标（模板定位）用于首帧闭环初始化与轨迹取证。
# 样本必须够新、分数够高才用于控制；否则退回归零，绝不用模型值冒充真实位置。
CURSOR_PROBE_FRESH_S = 0.15
CURSOR_PROBE_STABLE_S = 0.60
CURSOR_PROBE_MIN_SCORE = 0.65

# 首帧发出后的闭环校验：用画面实测光标复测落点，残差超过阈值就再修一次。
ALIGN_TOL_PX = 7.0             # 残差小于它算对齐（用户要求 6~8px）
ALIGN_MAX_CORRECTION_PX = 160.0  # 残差超过它就当误匹配/首帧没动，只对齐模型不追发
ALIGN_MAX_TRIES = 3            # 最多复测/修正几轮
ALIGN_SAMPLE_TIMEOUT_S = 0.30  # 每轮等“本次位移之后的新样本”的最长秒数
ALIGN_SETTLE_S = 0.15          # 位移结束后至少等这么久才认新样本（串流有延迟）


def step_input_for_frame_px(dist: float) -> float:
    """想要移动 dist 帧像素时，单次应发送的输入像素（≤10）。"""
    try:
        d = max(0.0, float(dist))
    except (TypeError, ValueError):
        return 0.0
    (s0, d0) = MOUSE_STEP_CAL[0]
    if d <= d0:
        return min(MOUSE_STEP_MAX_IN, d * s0 / d0)
    for (s_a, d_a), (s_b, d_b) in zip(MOUSE_STEP_CAL, MOUSE_STEP_CAL[1:]):
        if d_a <= d <= d_b:
            return min(MOUSE_STEP_MAX_IN,
                       s_a + (s_b - s_a) * (d - d_a) / (d_b - d_a))
    return MOUSE_STEP_MAX_IN


def step_frame_px(send: float) -> float:
    """单次发送 send 输入像素时，按实测表估计实际帧位移。"""
    try:
        s = max(0.0, min(MOUSE_STEP_MAX_IN, float(send)))
    except (TypeError, ValueError):
        return 0.0
    (s0, d0) = MOUSE_STEP_CAL[0]
    if s <= s0:
        return s * d0 / s0
    for (s_a, d_a), (s_b, d_b) in zip(MOUSE_STEP_CAL, MOUSE_STEP_CAL[1:]):
        if s_a <= s <= s_b:
            return d_a + (d_b - d_a) * (s - s_a) / (s_b - s_a)
    return MOUSE_STEP_CAL[-1][1]


# --------------------------------------------------------------------------- #
# shapes 轨迹落盘
# --------------------------------------------------------------------------- #
TRAJ_DIR_NAME = "ugp1_traj"     # 程序目录下的轨迹目录
TRAJ_FLUSH_FRAMES = 12          # 攒够这么多帧刷一次盘（不做 fsync）
TRAJ_FLUSH_SECONDS = 0.5        # 或距上次刷盘超过这么久就刷
TRAJ_VERSION = 1


def _as_box(value: Any) -> tuple[float, float, float, float] | None:
    """把 [x,y,w,h] / {x,y,w,h} / {x1,y1,x2,y2} 统一成 (x1,y1,x2,y2)。

    协议里的 client_rect / layout / dialog_roi 都是 [左上X, 左上Y, 宽, 高]；
    这里对常见字段名做容错，识别不出就返回 None（不影响主流程）。
    """
    if isinstance(value, dict):
        for key in ("bbox", "rect", "roi"):
            if key in value:
                return _as_box(value[key])
        try:
            if all(k in value for k in ("x1", "y1", "x2", "y2")):
                return (float(value["x1"]), float(value["y1"]),
                        float(value["x2"]), float(value["y2"]))
            if all(k in value for k in ("x", "y", "w", "h")):
                x, y, w, h = (float(value["x"]), float(value["y"]),
                              float(value["w"]), float(value["h"]))
                if w > 0 and h > 0:
                    return (x, y, x + w, y + h)
        except (TypeError, ValueError):
            return None
        return None
    if isinstance(value, (list, tuple)) and len(value) >= 4:
        try:
            x, y, w, h = (float(value[0]), float(value[1]),
                          float(value[2]), float(value[3]))
        except (TypeError, ValueError):
            return None
        if w > 0 and h > 0:
            return (x, y, x + w, y + h)
    return None


class Ugp1Bridge(QObject):
    """后台接收线程 + 动作执行；所有 Qt 信号都由工作线程发出，主线程接收。"""

    status_changed = Signal(str, str)   # state: connecting/connected/disconnected, detail
    frame_received = Signal(dict)       # 最近一帧的关键字段
    log = Signal(str)

    def __init__(self, core: InputCore, parent=None,
                 traj_dir: str | None = None) -> None:
        super().__init__(parent)
        self.core = core
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._client: SecureIpcClient | None = None
        self._generation = 0
        self._token = ""
        self._state = "disconnected"
        self._detail = "未连接"
        self._last_seq = 0
        self._last_click_id = 0
        self._exec_errors = 0
        # 鼠标输出总开关：默认停发（MOVE/CLICK/预热点击不发给 Moonlight）。
        # 状态解析、日志/提示、预览绿圈与品红轨迹都照常，界面可一键恢复。
        self._mouse_output = False
        self._last_output_log = 0.0
        # UM 的 MOVE/CLICK 帧只带 screen_point，不带 running/in_minigame/game_type。
        # 用最近一次「完整状态帧」的值兜底，否则动作帧会被状态门控整帧丢掉。
        self._state_running = False
        self._state_in_game = False
        self._state_game_type = ""
        # 最近一次 UM 报的窗口客户区 [left, top, w, h]（桌面绝对坐标）；
        # 首帧归零时用来把“左上角”换算成 screen_point 口径。
        self._client_rect = None
        # Moonlight 后台的“远端光标”模型（本机桌面绝对坐标）
        self._remote_pos: tuple[int, int] | None = None
        # 最近任务落点的时间戳（epoch 秒）：键鼠转发交接文件与 OBS/UM 落点取最新
        self._remote_pos_ts = 0.0
        self._last_move_send_at = 0.0
        # 由宿主注入：返回最近一次“画面里真实光标”的快照（线程安全，只读）
        self._cursor_probe_fn = None
        self._last_in_minigame = False
        self._gain = 1.0
        self._last_model_log = 0.0
        # 小游戏点击预热：配置的窗口客户区坐标、已处理的 (game_number, round_id)
        self._prewarm_click = PREWARM_DEFAULT_CLIENT
        self._prewarm_rounds: set[tuple[int, int]] = set()
        self._prewarm_focus_claimed = False
        self._client_rect_cache: tuple[int, int, int, int] | None = None
        # 最近一次 UM 报的画面尺寸 [w, h]；有它才能算客户区里的黑边
        self._frame_size_cache: tuple[int, int] | None = None
        # UM 状态文件：主进程写，脚本子进程按文件时间戳读取
        self._um_lock = threading.RLock()
        self._um_path = os.path.join(app_dir(), UM_STATE_NAME)
        self._um_last_write = 0.0
        self._um_last_sig = None
        # 最近一次 UM 鼠标信息（坐标/动作/时间戳/状态），只发布、不在这里执行
        self._um_mouse: dict[str, Any] | None = None
        # 转发归属：True=主程序用串口转发 UM 鼠标（脚本未运行）；
        # False=交给脚本（主程序不得同时发串口，避免抢 COM 口）。
        self._main_forward = False
        self._forward_err_at = 0.0

        # shapes 轨迹：每局一个 jsonl，缓冲写盘（只在 shapes 期间打开）
        self._traj_lock = threading.RLock()
        self._traj_dir = str(traj_dir) if traj_dir else os.path.join(app_dir(), TRAJ_DIR_NAME)
        self._traj_fh = None
        self._traj_path = ""
        self._traj_key: tuple[int, int] | None = None
        self._traj_gen: int | None = None
        self._traj_buf: list[str] = []
        self._traj_buf_at = 0.0
        self._traj_lines = 0
        self._traj_error_logged = False
        # 重启续接：从 um_state.json 恢复最近一次鼠标目标，作为下一次移动的
        # 起点（主程序重启后第一次 OBS 移动不再从随机近点瞬移过去）。
        self._restore_remote_pos()

    def _seed_rect(self):
        """把归一化 u,v 换算回屏幕坐标用的显示内容区 (left, top, w, h)。

        键鼠转发按窗口客户区归一化，但远端画面在客户区里是 aspect-fit 的
        content box（去黑边）；返回 raw 客户区会横向偏 ~50px，所以统一换算成
        content_rect 后再用（与 um_state 的 client_rect / 脚本指针模型同口径）。
        """
        raw = None
        fn = getattr(self, "_target_rect", None)
        if callable(fn):
            try:
                r = fn()
                if isinstance(r, (list, tuple)) and len(r) >= 4:
                    left, top, w, h = (float(v) for v in r[:4])
                    if w > 1 and h > 1:
                        raw = (left, top, w, h)
            except Exception:
                raw = None
        if raw is None:
            for attr in ("_client_rect_cache", "_client_rect"):
                c = getattr(self, attr, None)
                try:
                    if isinstance(c, (list, tuple)) and len(c) >= 4:
                        left, top, w, h = (float(v) for v in c[:4])
                        if w > 1 and h > 1:
                            raw = (left, top, w, h)
                            break
                except (TypeError, ValueError):
                    continue
        if raw is None:
            return None
        frame = (getattr(self, "_frame_size_cache", None)
                 or getattr(self, "_frame_size", None))
        try:
            if (isinstance(frame, (list, tuple)) and len(frame) >= 2
                    and float(frame[0]) > 1 and float(frame[1]) > 1):
                from .coords import content_rect
                box = content_rect(list(raw), [float(frame[0]), float(frame[1])])
                if box is not None and box[2] > 1 and box[3] > 1:
                    return box
        except Exception:
            pass
        return raw

    def note_remote_norm(self, u, v, ts=None) -> None:
        """按归一化 (u,v)（键鼠转发落盘口径）换算屏幕点并记录为远端落点。"""
        box = self._seed_rect()
        if box is None:
            return
        try:
            left, top, w, h = box
            uu = min(max(float(u), 0.0), 1.0)
            vv = min(max(float(v), 0.0), 1.0)
        except (TypeError, ValueError):
            return
        self.note_remote_pos(left + uu * (w - 1.0), top + vv * (h - 1.0), ts=ts)

    @staticmethod
    def _seed_from_cursor_file(path: str, rect):
        """读 mouse_cursor_state.json（键鼠转发/脚本指针落盘）：返回 (ts, (x, y))。"""
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        try:
            ts = float(data.get("ts") or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        try:
            if "u" in data and "v" in data and rect is not None:
                left, top, w, h = rect
                u = min(max(float(data["u"]), 0.0), 1.0)
                v = min(max(float(data["v"]), 0.0), 1.0)
                return ts, (left + u * (w - 1.0), top + v * (h - 1.0))
            if "x" in data and "y" in data:
                return ts, (float(data["x"]), float(data["y"]))
        except (TypeError, ValueError, KeyError):
            return None
        return None

    def _restore_remote_pos(self) -> None:
        """恢复最近一次远端鼠标落点，作下次拟人化移动的起点。

        来源两份取时间戳最新的：
        - mouse_cursor_state.json：键鼠转发每 1s 及停止时写的归一化 (u,v)，
          或脚本指针模型落盘的屏幕 (x,y)；
        - um_state.json 的 mouse.screen_point（UM 在线时）。
        重启/重连/键鼠转发结束后首帧都从该落点起步，不再从随机近点瞬移。
        """
        rect = self._seed_rect()
        best = None
        folder = os.path.dirname(self._um_path or "")
        if folder:
            seed = self._seed_from_cursor_file(
                os.path.join(folder, "mouse_cursor_state.json"), rect)
            if seed is not None:
                best = seed
        try:
            with open(self._um_path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            mouse = payload.get("mouse") or {}
            spt = mouse.get("screen_point")
            if isinstance(spt, (list, tuple)) and len(spt) >= 2:
                try:
                    ts = float(mouse.get("ts") or payload.get("wall") or 0.0)
                except (TypeError, ValueError):
                    ts = 0.0
                cand = (ts, (float(spt[0]), float(spt[1])))
                if best is None or cand[0] >= best[0]:
                    best = cand
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        if best is None:
            return
        ts, (x, y) = best
        if ts < float(getattr(self, "_remote_pos_ts", 0.0) or 0.0):
            return
        self.note_remote_pos(x, y, ts=ts, sync_core=True)

    def note_remote_pos(self, x, y, ts=None, sync_core: bool = True) -> None:
        """记录远端光标落点（键鼠转发交接/OBS/UM 移动后），同步能力层指针模型。"""
        try:
            fx, fy = float(x), float(y)
        except (TypeError, ValueError):
            return
        if not (math.isfinite(fx) and math.isfinite(fy)):
            return
        try:
            pos = (int(round(fx)), int(round(fy)))
            fts = float(time.time() if ts is None else ts)
            if not math.isfinite(fts):
                fts = time.time()
        except (TypeError, ValueError, OverflowError):
            return
        with self._lock:
            self._remote_pos = pos
            self._remote_pos_ts = fts
        if sync_core:
            setter = getattr(self.core, "set_cursor_model", None)
            if callable(setter):
                try:
                    setter(fx, fy)
                except Exception:
                    pass

    # ------------------------------------------------------------------ #
    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def detail(self) -> str:
        with self._lock:
            return self._detail

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self, token_hex: str) -> None:
        token = str(token_hex or "").strip()
        if not valid_token(token):
            self._set_state("disconnected", "配对密钥必须是 64 位 HEX")
            return
        self.stop(reason="重新连接", release=True, quiet=True)
        stop_ev = threading.Event()
        with self._lock:
            self._token = token
            self._last_seq = 0
            self._last_click_id = 0
            self._exec_errors = 0
            # 重连不清空远端光标模型：从状态文件恢复上次落点，移动轨迹续接
            self._restore_remote_pos()
            self._last_in_minigame = False
            self._prewarm_rounds = set()
            self._prewarm_focus_claimed = False
            self._client_rect_cache = None
            self._frame_size_cache = None
            self._stop = stop_ev
            gen = self._generation
        self._thread = threading.Thread(target=self._run, args=(gen, stop_ev), daemon=True,
                                        name="Ugp1Bridge")
        self._thread.start()

    def stop(self, reason: str = "手动断开", release: bool = True,
             quiet: bool = False) -> None:
        was_active = self.running or self.state != "disconnected"
        with self._lock:
            stop_ev = self._stop
            stop_ev.set()
            self._generation += 1
            self._remote_pos = None
            self._last_in_minigame = False
            self._state_running = False
            self._state_in_game = False
            self._state_game_type = ""
            client = self._client
            self._client = None
            worker = self._thread
        if client is not None:
            try:
                client.close()      # 让阻塞中的 read_frame 尽快退出
            except Exception:
                pass
        if worker is not None and worker is not threading.current_thread() and worker.is_alive():
            try:
                worker.join(timeout=0.5)
            except Exception:
                pass
        if release and self.main_forward_enabled() and not getattr(self.core, "_manual_forward", False):
            try:
                self.core.release_all()
            except Exception:
                pass
        if was_active or not quiet:
            self._set_state("disconnected", reason)
            if not quiet:
                self.log.emit(f"[桥接] 已断开：{reason}（按住的鼠标按钮已释放）")
        else:
            self._write_um_state(False, reason)
        self._traj_close(reason)

    def set_gain(self, gain: float, log: bool = True) -> None:
        """远端鼠标增益：实际位移 / 发送位移。发送量 = delta / 增益。"""
        try:
            value = float(gain)
        except (TypeError, ValueError):
            value = 1.0
        value = max(0.20, min(5.0, value))
        with self._lock:
            self._gain = value
        if log:
            self.log.emit(
                f"[桥接] 远端鼠标增益={value:.2f}"
                "（实际位移/发送位移；发送量=delta/增益）")

    def set_prewarm_click(self, point, log: bool = True) -> None:
        """设置小游戏点击预热的空白点（Moonlight 窗口客户区像素）。"""
        try:
            px, py = int(point[0]), int(point[1])
        except (TypeError, ValueError, IndexError):
            px, py = PREWARM_DEFAULT_CLIENT
        px = max(0, min(8192, px))
        py = max(0, min(8192, py))
        with self._lock:
            self._prewarm_click = (px, py)
        if log:
            self.log.emit(f"[桥接] 小游戏点击预热坐标=({px},{py})（窗口客户区像素）")

    def set_mouse_output(self, enabled: bool, log: bool = True) -> None:
        """鼠标输出总开关：关闭时 MOVE/CLICK/预热点击都不发给 Moonlight。

        只拦“真正注入鼠标”这一步；UM 连接/解密/状态解析、日志与断线提示、
        预览的绿圈/品红轨迹都不受影响。默认关闭，可在界面一键恢复。
        """
        enabled = bool(enabled)
        with self._lock:
            changed = enabled != self._mouse_output
            self._mouse_output = enabled
            self._last_output_log = 0.0
        if changed and log:
            if enabled:
                self.log.emit("[桥接] 鼠标输出已恢复：move/click 目标会下发给执行后端")
            else:
                self.log.emit("[桥接] 鼠标输出已停发：move/click 目标不再下发"
                              "（状态/提示/预览照常）")

    def mouse_output_enabled(self) -> bool:
        with self._lock:
            return bool(self._mouse_output)

    def set_mouse_forward(self, enabled: bool, log: bool = True) -> None:
        """切换转发归属：True=主程序转发（脚本未运行）；False=交给脚本。

        脚本运行期间主程序不得同时发串口，否则会抢 COM 口；这里仅切标志，
        让 `_handle_frame` 决定是主程序注入还是写状态文件给脚本。
        """
        enabled = bool(enabled)
        with self._lock:
            changed = enabled != self._main_forward
            self._main_forward = enabled
            self._forward_err_at = 0.0
        if changed and log:
            if enabled:
                self.log.emit("[转发] 归属=主程序：插件目标由主程序经串口转发"
                              "（脚本未运行，串口由主程序占用）")
            else:
                self.log.emit("[转发] 归属=脚本：主程序停止串口鼠标发送，"
                              "桥接目标写入状态文件交给脚本执行")

    def main_forward_enabled(self) -> bool:
        with self._lock:
            return bool(self._main_forward)

    def _log_mouse_suppressed(self, action: str, point) -> None:
        """停发时每 30s 最多提示一次，避免逐帧刷日志。"""
        now = time.monotonic()
        with self._lock:
            if now - self._last_output_log < 30.0:
                return
            self._last_output_log = now
        try:
            target = f"({int(point[0])},{int(point[1])})"
        except (TypeError, ValueError, IndexError):
            target = "未知"
        self.log.emit(f"[桥接] 鼠标输出已停发：{action} 目标={target} 不会下发"
                      "（界面第 7 区勾选「鼠标输出」可恢复）")

    def reset_cursor_model(self, reason: str = "") -> None:
        """丢弃远端光标模型；下一帧 MOVE/CLICK 视作已对齐。"""
        with self._lock:
            self._remote_pos = None
        if reason:
            self.log.emit(f"[桥接] 远端光标模型已重置（{reason}），下一帧视作对齐")

    # ------------------------------------------------------------------ #
    def _set_state(self, state: str, detail: str) -> None:
        with self._lock:
            self._state = state
            self._detail = detail
        self._write_um_state(state == "connected", detail)
        self.status_changed.emit(state, detail)

    def _write_um_state(self, connected: bool, detail: str = "",
                        data: dict[str, Any] | None = None,
                        msg_type: int = 0) -> None:
        """把 UM 的最近状态原子写到程序目录，供脚本子进程读取。"""
        data = data or {}
        try:
            game_number = int(data.get("game_number") or 0)
            round_id = int(data.get("round_id") or 0)
            seq = int(data.get("seq") or 0)
        except (TypeError, ValueError):
            game_number = round_id = seq = 0
        now_m = time.monotonic()
        with self._um_lock:
            if connected:
                self._update_um_mouse_locked(data, seq, now_m)
            else:
                self._um_mouse = None
            mouse = None
            if self._um_mouse is not None:
                # 主程序转发时对脚本标记 enabled=False：脚本即使读到也不执行，
                # 避免脚本与主程序同时向目标机发鼠标、抢同一个 COM 口。
                mouse = dict(self._um_mouse,
                             enabled=(self.mouse_output_enabled()
                                      and not self.main_forward_enabled()))
            mouse_sig = None
            if mouse is not None:
                mouse_sig = (tuple(mouse.get("screen_point") or ()),
                             str(mouse.get("action") or ""),
                             int(mouse.get("action_id") or 0),
                             bool(mouse.get("enabled")))
            sig = (bool(connected), seq, bool(data.get("in_minigame")),
                   str(data.get("game_type") or ""), str(data.get("phase") or ""),
                   bool(data.get("running")), game_number, round_id, mouse_sig)
            if data and sig == self._um_last_sig and now_m - self._um_last_write < 0.1:
                return
            self._um_last_sig = sig
            self._um_last_write = now_m
            payload = {
                "connected": bool(connected),
                "in_minigame": bool(data.get("in_minigame")),
                "running": bool(data.get("running")),
                "game_type": str(data.get("game_type") or ""),
                "phase": str(data.get("phase") or ""),
                "game_number": game_number,
                "round_id": round_id,
                "seq": seq,
                "msg_type": int(msg_type),
                "ts": now_m,
                "wall": time.time(),
                "detail": str(detail or ""),
                "mouse": mouse,
            }
            shm_ok = False
            try:
                from . import shm_ipc as _shm_ipc
                shm_ok = bool(_shm_ipc.write_channel(self._um_path, payload, size=32768))
            except Exception:
                shm_ok = False
            disk_edge = (bool(connected), bool(payload["in_minigame"]),
                         bool(payload["running"]), str(payload["game_type"]))
            need_disk = (not shm_ok) or (
                disk_edge != getattr(self, "_um_last_disk_edge", None))
            if not need_disk:
                return
            tmp = f"{self._um_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, allow_nan=False)
                for _attempt in range(3):
                    try:
                        os.replace(tmp, self._um_path)
                        self._um_last_disk_edge = disk_edge
                        break
                    except PermissionError:
                        if _attempt == 2:
                            raise
                        time.sleep(0.01)
            except (OSError, ValueError):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _update_um_mouse_locked(self, data: dict[str, Any], seq: int,
                                now_m: float) -> None:
        """记录最近一次有效的 UM 鼠标目标（调用方已持有 _um_lock）。

        只有 MOVE/CLICK 动作帧才更新，避免状态/心跳帧把旧坐标的时间戳刷新。
        """
        action = str(data.get("action") or "NONE").strip().upper()
        if action not in ("MOVE", "CLICK"):
            return
        spt = data.get("screen_point")
        if not (isinstance(spt, (list, tuple)) and len(spt) >= 2):
            return
        try:
            fx, fy = float(spt[0]), float(spt[1])
            if not (math.isfinite(fx) and math.isfinite(fy)):
                return
            mx = int(round(fx))
            my = int(round(fy))
        except (TypeError, ValueError, OverflowError):
            return

        def _pair(value):
            if isinstance(value, (list, tuple)) and len(value) >= 2:
                try:
                    a, b = float(value[0]), float(value[1])
                    if math.isfinite(a) and math.isfinite(b):
                        return [int(round(a)), int(round(b))]
                except (TypeError, ValueError, OverflowError):
                    return None
            return None

        def _rect(value):
            if isinstance(value, (list, tuple)) and len(value) >= 4:
                try:
                    vals = [float(value[i]) for i in range(4)]
                    if all(math.isfinite(v) for v in vals):
                        return [int(round(v)) for v in vals]
                except (TypeError, ValueError, OverflowError):
                    return None
            return None

        def _int(value):
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0

        # 动作帧可能只带 screen_point；client_rect/frame_size 用最近一次缓存兜底，
        # 保证脚本侧与主程序转发拿到的是同一套换算基准。
        rect = _rect(data.get("client_rect"))
        frame = _pair(data.get("frame_size"))
        if rect is None:
            rect = self._client_rect_cache   # 不可变元组，无锁读取即可
        if frame is None:
            frame = self._frame_size_cache

        self._um_mouse = {
            "screen_point": [mx, my],
            "client_point": _pair(data.get("client_point")),
            "client_rect": list(rect) if rect else None,
            "frame_size": list(frame) if frame else None,
            "action": action,
            "action_id": _int(data.get("action_id")),
            "click": action == "CLICK",
            "running": bool(data.get("running")),
            "in_minigame": bool(data.get("in_minigame")),
            "game_type": str(data.get("game_type") or ""),
            "game_number": _int(data.get("game_number")),
            "round_id": _int(data.get("round_id")),
            "seq": int(seq),
            "ts": time.time(),
            "mono": float(now_m),
        }

    # ---------------------------- shapes 轨迹 ---------------------------- #
    @staticmethod
    def _traj_targets(data: dict[str, Any]):
        """返回 (frame_point, screen_point)。

        frame_point 用 client_point（与会话日志 last_follow.frame_point 同空间）；
        没有 client_point 时由 screen_point 减 client_rect 左上角推出来。
        """
        frame_point = None
        screen_point = None
        try:
            cp = data.get("client_point")
            if isinstance(cp, (list, tuple)) and len(cp) >= 2:
                cx, cy = float(cp[0]), float(cp[1])
                if math.isfinite(cx) and math.isfinite(cy):
                    frame_point = [int(round(cx)), int(round(cy))]
        except (TypeError, ValueError, OverflowError):
            frame_point = None
        try:
            sp = data.get("screen_point")
            if isinstance(sp, (list, tuple)) and len(sp) >= 2:
                sx, sy = float(sp[0]), float(sp[1])
                if math.isfinite(sx) and math.isfinite(sy):
                    screen_point = [int(round(sx)), int(round(sy))]
        except (TypeError, ValueError, OverflowError):
            screen_point = None
        if frame_point is None and screen_point is not None:
            rect = data.get("client_rect")
            try:
                if isinstance(rect, (list, tuple)) and len(rect) >= 4:
                    rx, ry = float(rect[0]), float(rect[1])
                    if math.isfinite(rx) and math.isfinite(ry):
                        frame_point = [screen_point[0] - int(round(rx)),
                                       screen_point[1] - int(round(ry))]
            except (TypeError, ValueError, OverflowError):
                pass
        return frame_point, screen_point

    _TRAJ_MAX_FILES = 100

    def _traj_prune_locked(self, keep_path: str = "") -> None:
        try:
            entries = []
            for name in os.listdir(self._traj_dir):
                if not (name.startswith("shapes_") and name.endswith(".jsonl")):
                    continue
                full = os.path.join(self._traj_dir, name)
                if keep_path and os.path.abspath(full) == os.path.abspath(keep_path):
                    continue
                try:
                    mtime = os.path.getmtime(full)
                except OSError:
                    mtime = 0.0
                entries.append((mtime, full))
            limit = max(1, int(self._TRAJ_MAX_FILES) - (1 if keep_path else 0))
            if len(entries) > limit:
                entries.sort(key=lambda item: item[0])
                for _, old_path in entries[:-limit]:
                    try:
                        os.unlink(old_path)
                    except OSError:
                        pass
        except OSError:
            pass

    def _traj_open_locked(self, key: tuple[int, int], data: dict[str, Any],
                          gen: int | None) -> None:
        os.makedirs(self._traj_dir, exist_ok=True)
        game_number, round_id = key
        stamp = time.strftime("%Y%m%d_%H%M%S")
        base = f"shapes_g{game_number:02d}_r{round_id}_{stamp}"
        path = os.path.join(self._traj_dir, base + ".jsonl")
        index = 2
        while os.path.exists(path):
            path = os.path.join(self._traj_dir, f"{base}_{index}.jsonl")
            index += 1
        fh = open(path, "w", encoding="utf-8")
        header = {
            "type": "header", "version": TRAJ_VERSION,
            "created_wall": round(time.time(), 3),
            "created_mono": round(time.monotonic(), 3),
            "game_number": game_number, "round_id": round_id,
            "seq": data.get("seq"), "v": data.get("v"),
            "client_rect": data.get("client_rect"),
            "frame_size": data.get("frame_size"),
            "note": ("shapes 轨迹；每行 type=frame。frame_point/screen_point 是 UM 目标；"
                     "cursor_* 是画面里模板实测的真实光标（cursor_ok=false 表示未定位到，"
                     "此时 cursor_screen 为 null，绝不是模型值）；align 是首帧初始化方式；"
                     "align_done/align_checked/align_tries/align_steps/align_residual 是"
                     "首帧闭环校验的结果、实测次数、修正次数和每次修正前的残差"),
        }
        fh.write(json.dumps(header, ensure_ascii=False) + "\n")
        fh.flush()
        self._traj_fh = fh
        self._traj_path = path
        self._traj_key = key
        self._traj_gen = gen
        self._traj_buf = []
        self._traj_buf_at = time.monotonic()
        self._traj_lines = 0
        self._traj_prune_locked(keep_path=path)
        self.log.emit(f"[UGP1] 轨迹记录开始：{os.path.basename(path)}"
                      f"（第{game_number}局/轮{round_id}）")

    def _traj_ensure(self, data: dict[str, Any], gen: int | None) -> None:
        """确保当前局有打开的轨迹文件；局号变化时自动换文件。"""
        key = self._round_key(data)
        with self._traj_lock:
            if self._traj_fh is not None and self._traj_key == key:
                return
            self._traj_close_locked("切换新局")
            try:
                self._traj_open_locked(key, data, gen)
            except OSError as exc:
                if not self._traj_error_logged:
                    self._traj_error_logged = True
                    self.log.emit(f"[UGP1] 轨迹记录不可用（只记一次）：{exc}")

    def _traj_write_locked(self, record: dict[str, Any], gen: int | None) -> None:
        if self._traj_fh is None:
            return
        if gen is not None and self._traj_gen is not None and gen != self._traj_gen:
            return                      # 旧连接线程的延迟帧，不写到新文件
        try:
            self._traj_buf.append(json.dumps(record, ensure_ascii=False))
            self._traj_lines += 1
            now = time.monotonic()
            if (len(self._traj_buf) >= TRAJ_FLUSH_FRAMES
                    or now - self._traj_buf_at >= TRAJ_FLUSH_SECONDS):
                self._traj_fh.write("\n".join(self._traj_buf) + "\n")
                self._traj_buf.clear()
                self._traj_fh.flush()   # 只刷到系统缓冲，不做 fsync
                self._traj_buf_at = now
        except (OSError, ValueError) as exc:
            if not self._traj_error_logged:
                self._traj_error_logged = True
                self.log.emit(f"[UGP1] 轨迹写入失败（只记一次）：{exc}")
            self._traj_close_locked("写入失败")

    def _traj_flush_locked(self) -> None:
        if self._traj_fh is None:
            return
        try:
            if self._traj_buf:
                self._traj_fh.write("\n".join(self._traj_buf) + "\n")
                self._traj_buf.clear()
                self._traj_fh.flush()
        except (OSError, ValueError):
            pass

    def _traj_close_locked(self, reason: str) -> None:
        fh = self._traj_fh
        if fh is None:
            return
        self._traj_flush_locked()
        try:
            fh.close()
        except (OSError, ValueError):
            pass
        lines = self._traj_lines
        name = os.path.basename(self._traj_path)
        self._traj_fh = None
        self._traj_key = None
        self._traj_gen = None
        self._traj_buf_at = 0.0
        self.log.emit(f"[UGP1] 轨迹记录结束：{lines} 帧 → {name}（{reason}）")

    def _traj_flush(self) -> None:
        with self._traj_lock:
            self._traj_flush_locked()

    def _traj_close(self, reason: str, gen: int | None = None) -> None:
        with self._traj_lock:
            if (gen is not None and self._traj_gen is not None
                    and gen != self._traj_gen):
                return
            self._traj_close_locked(reason)

    def _traj_append(self, data: dict[str, Any], info: dict[str, Any] | None,
                     prewarm: bool, note: str, gen: int | None) -> None:
        """写一帧轨迹记录（只在 shapes 且文件已打开时生效）。"""
        if self._traj_fh is None:
            return
        with self._lock:
            model_after = list(self._remote_pos) if self._remote_pos else None
        info = info or {}
        model_before = info.get("model_from")
        if model_before is None and not info:
            model_before = model_after
        frame_point, screen_point = self._traj_targets(data)
        action_id = 0
        try:
            action_id = int(data.get("action_id") or 0)
        except (TypeError, ValueError):
            action_id = 0
        game_number, round_id = self._traj_key or self._round_key(data)
        record = {
            "type": "frame",
            "wall": round(time.time(), 3),
            "mono": round(time.monotonic(), 3),
            "ts": data.get("ts"),
            "seq": int(data.get("seq") or 0),
            "game_number": game_number,
            "round_id": round_id,
            "phase": data.get("phase"),
            "game_type": "shapes",
            "action": data.get("action"),
            "action_id": action_id,
            "prewarm": bool(prewarm),
            "frame_point": frame_point,
            "screen_point": screen_point,
            "client_point": data.get("client_point"),
            "client_rect": data.get("client_rect"),
            "model_before": model_before,
            "model": model_after,
            "delta": info.get("delta"),
            "send": info.get("send"),
            "gain": info.get("gain"),
            "backend": info.get("backend"),
            "align": info.get("init"),
            "align_done": info.get("align_done"),
            "align_tries": info.get("align_tries"),
            "align_checked": info.get("align_checked"),
            "align_steps": info.get("align_steps"),
            "align_residual": info.get("align_residual"),
            "align_reason": info.get("align_reason"),
            "target_clamped": info.get("target_clamped"),
            "extra": info.get("extra"),
            "note": note or info.get("note") or "",
        }
        # 画面实测光标：只记录模板真实定位结果；没有/分数低就明确标 False，
        # 绝不用模型值冒充真实光标。
        probe = self._read_cursor_probe()
        if probe:
            try:
                age_ms = round((time.time() - float(probe.get("wall") or 0.0))
                               * 1000.0, 1)
            except (TypeError, ValueError):
                age_ms = None
            record.update({
                "cursor_ok": bool(probe.get("ok")),
                "cursor_screen": probe.get("screen"),
                "cursor_client": probe.get("client"),
                "cursor_score": probe.get("score"),
                "cursor_age_ms": age_ms,
                "cursor_stable": bool(probe.get("stable")),
                "cursor_key_match": bool(self._traj_key is not None
                                         and probe.get("key") == list(self._traj_key)),
                "cursor_reason": str(probe.get("reason") or ""),
            })
        else:
            record.update({
                "cursor_ok": False, "cursor_screen": None, "cursor_client": None,
                "cursor_score": None, "cursor_age_ms": None,
                "cursor_stable": False, "cursor_key_match": False,
                "cursor_reason": "no_probe",
            })
        with self._traj_lock:
            self._traj_write_locked(record, gen)

    def _run(self, gen: int, stop_ev: threading.Event | None = None) -> None:
        stop_event = self._stop if stop_ev is None else stop_ev
        failures = 0
        while not stop_event.is_set() and gen == self._generation:
            self._set_state("connecting", "握手中…")
            client = SecureIpcClient(token_hex=self._token)
            with self._lock:
                self._client = client
            stage = "connect"
            try:
                client.connect(timeout_sec=2.5)
                failures = 0
                with self._lock:
                    self._last_seq = 0
                    self._last_click_id = 0
                    # 连接建立：恢复上次落点（状态文件），轨迹续接
                    self._restore_remote_pos()
                    self._last_in_minigame = False
                    self._state_running = False
                    self._state_in_game = False
                    self._state_game_type = ""
                    # 新连接：下一次预热点击重新判定为“激活窗口那一下”
                    self._prewarm_focus_claimed = False
                self._set_state("connected", f"已连接 {client.pipe_name}")
                self.log.emit(
                    f"[UGP1] 已连接：管道 {client.pipe_name}"
                    "（鼠标目标写入 um_state.json，由脚本执行）")
                stage = "frame"
                while not stop_event.is_set() and gen == self._generation:
                    msg_type, data = client.read_frame(timeout_sec=1.0)
                    self._handle_frame(msg_type, data, gen)
                reason = "已停止"
            except Exception as exc:  # noqa: BLE001 - 所有失败都进入重连
                reason = classify_connect_error(exc, stage)
            finally:
                try:
                    client.close()
                except Exception:
                    pass
                with self._lock:
                    if self._client is client:
                        self._client = None
                # 连接断开/重连：把已收到的轨迹刷盘，本轮文件继续保留
                self._traj_flush()
            if stop_event.is_set() or gen != self._generation:
                break
            failures += 1
            # 审计 F1（2026-12-19）：原退避上限 1.5s，对端未开启安全输出时
            # 每 1.5s 一条断开日志无限刷屏（实测断开 2000+ 条/小时）。
            # 指数退避到 30s：对端开启后会很快连上，未开启则低频重试。
            delay = min(30.0, 1.0 * (2 ** min(failures - 1, 5)))
            _hint = ("；对端未开启安全加密输出，保持低频重连"
                     if "管道不存在" in str(reason) else "")
            self._set_state(
                "disconnected", f"{reason}；{delay:.1f}s 后重连{_hint}")
            self.log.emit(f"[UGP1] 连接断开：{reason}（{delay:.1f}s 后重连）{_hint}")
            if stop_event.wait(delay):
                break
        self._traj_close("连接结束", gen)

    # ------------------------------------------------------------------ #
    def _handle_frame(self, msg_type: int, data: dict[str, Any],
                      gen: int | None = None) -> None:
        # 动作帧（MOVE/CLICK）不带游戏状态：缺字段就沿用最近一次完整状态帧。
        # 之前这里直接 data.get，MOVE 帧 running/in_minigame 都是 False，
        # 会在下面的状态门控处整帧 return，导致远端从来收不到位移。
        try:
            seq = int(data.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        if seq <= 1:
            self._state_running = False
            self._state_in_game = False
            self._state_game_type = ""
        if "running" in data:
            self._state_running = bool(data.get("running"))
        if "in_minigame" in data:
            self._state_in_game = bool(data.get("in_minigame"))
        if data.get("game_type") is not None:
            self._state_game_type = str(data.get("game_type") or "")
        rect = data.get("client_rect")
        if isinstance(rect, (list, tuple)) and len(rect) >= 4:
            try:
                self._client_rect = [int(v) for v in rect[:4]]
            except (TypeError, ValueError):
                pass
        running = self._state_running
        in_game = self._state_in_game and running
        if not running:
            self._state_in_game = False
        game_type = data.get("game_type") or self._state_game_type
        # 本帧动作前的指针模型位置（上一落点/键鼠转发结束位置）：给预览轨迹当起点，
        # 否则品红线只能从 OBS 第一帧目标点开始画，看不到真实起点。
        with self._lock:
            _model_before = list(self._remote_pos) if self._remote_pos else None

        view = {
            "msg_type": int(msg_type),
            "seq": data.get("seq"),
            "v": data.get("v"),
            "running": running,
            "in_minigame": in_game,
            "game_type": game_type,
            "phase": data.get("phase"),
            "action": data.get("action"),
            "action_id": data.get("action_id"),
            "game_number": data.get("game_number"),
            "round_id": data.get("round_id"),
            # 鼠标位置（本机桌面绝对坐标）；没有目标时为 None。
            # 只给预览标注用，不参与动作执行。
            "screen_point": data.get("screen_point"),
            "model_before": _model_before,
        }
        self.frame_received.emit(view)
        # 状态文件也写有效值，避免动作帧把 in_minigame/game_type 刷成空
        state_data = data
        if ("running" not in data or "in_minigame" not in data
                or data.get("game_type") is None):
            state_data = dict(data)
            state_data.setdefault("running", running)
            state_data.setdefault("in_minigame", in_game)
            state_data.setdefault("game_type", game_type)
        # 记住最近一次有效的窗口客户区矩形：进入沿那帧偶尔不带 client_rect 时预热仍可定位
        rect = data.get("client_rect")
        if isinstance(rect, (list, tuple)) and len(rect) >= 4:
            try:
                r_left, r_top = int(rect[0]), int(rect[1])
                r_w, r_h = int(rect[2]), int(rect[3])
                if r_w > 0 and r_h > 0:
                    with self._lock:
                        self._client_rect_cache = (r_left, r_top, r_w, r_h)
            except (TypeError, ValueError):
                pass

        # 画面尺寸同样缓存：动作帧偶尔不带 frame_size，转发时用最近一次的值
        frame_size = data.get("frame_size")
        if isinstance(frame_size, (list, tuple)) and len(frame_size) >= 2:
            try:
                f_w, f_h = int(frame_size[0]), int(frame_size[1])
                if f_w > 0 and f_h > 0:
                    with self._lock:
                        self._frame_size_cache = (f_w, f_h)
            except (TypeError, ValueError):
                pass

        # 缓存先更新，再写状态文件：动作帧即使不带 client_rect/frame_size，
        # 脚本读到的也是同一套基准。
        self._write_um_state(True, "", state_data, msg_type)

        if seq <= 1:
            self._last_click_id = 0
            # 新会话不清空远端光标模型：恢复状态文件里的上次落点，轨迹续接
            self._restore_remote_pos()
        if not running:
            self._last_click_id = 0
            self._last_in_minigame = False
        if not in_game:
            self._last_in_minigame = False
            self._traj_close("离开小游戏", gen)

        # 心跳只用于保活/状态重置，绝不触发动作
        if int(msg_type) != MSG_ENCRYPTED_DATA:
            return
        if not running or not in_game:
            return

        is_shapes = str(game_type or "").strip().lower() == "shapes"
        if is_shapes:
            self._traj_ensure(data, gen)
        else:
            self._traj_close("非 shapes", gen)

        if not self._last_in_minigame:
            # 新一局小游戏：光标目标改由脚本执行，这里只重置展示模型
            with self._lock:
                self._remote_pos = None
            self._last_in_minigame = True

        action = str(data.get("action") or "NONE").strip().upper()
        if action not in ("MOVE", "CLICK"):
            self._traj_append(data, None, False, f"动作={action}", gen)
            return

        action_id = 0
        try:
            action_id = int(data.get("action_id") or 0)
        except (TypeError, ValueError):
            action_id = 0
        if action == "CLICK" and action_id > 0:
            if action_id == self._last_click_id:
                self._traj_append(data, None, False, "重复点击已忽略", gen)
                return
            if action_id < self._last_click_id:
                self._last_click_id = 0
            self._last_click_id = action_id

        point = resolve_screen_point(data)
        if point is None:
            self._traj_append(data, None, False, "无目标点", gen)
            return
        if not self.mouse_output_enabled():
            # 停发：目标仍写入 um_state.json，但脚本会看到 enabled=False 不执行
            self._log_mouse_suppressed(action, point)
            self._traj_append(data,
                              {"backend": "off", "model_from": None,
                               "delta": None, "send": None, "gain": None,
                               "suppressed": True},
                              False, "鼠标输出停发", gen)
            return
        # 归属=主程序：直接经物理串口转发（脚本未运行，串口由主程序占用）。
        if self.main_forward_enabled():
            self._forward_via_core(action, point, data, gen)
            return
        # 归属=脚本：目标已写进 um_state.json，由脚本子进程读取后自己换算执行。
        with self._lock:
            self._remote_pos = (int(point[0]), int(point[1]))
            self._remote_pos_ts = time.time()
        exec_info: dict[str, Any] = {
            "backend": "script", "model_from": None, "delta": None,
            "send": {"screen_point": [int(point[0]), int(point[1])]},
            "gain": None, "action": action}
        self._traj_append(data, exec_info, False, "", gen)

    def _forward_via_core(self, action: str, point, data: dict[str, Any],
                          gen: int | None) -> None:
        """归属=主程序：把 UM 目标换算成串口绝对坐标并用物理输出发送。"""
        rect = data.get("client_rect")
        frame_size = data.get("frame_size")
        with self._lock:
            if not (isinstance(rect, (list, tuple)) and len(rect) >= 4):
                rect = self._client_rect_cache
            if not (isinstance(frame_size, (list, tuple)) and len(frame_size) >= 2):
                frame_size = self._frame_size_cache
        abs_pt = screen_point_to_abs(point, rect, frame_size)
        if abs_pt is None:
            now = time.monotonic()
            if now - self._forward_err_at >= 5.0:
                self._forward_err_at = now
                self.log.emit("[转发] 主程序转发跳过：缺少有效的窗口客户区，"
                              "无法把 UM 坐标换算成串口坐标")
            self._traj_append(data, {"backend": "main-serial", "model_from": None,
                                     "delta": None, "send": None, "gain": None,
                                     "note": "no-client_rect"},
                              False, "无客户区", gen)
            return
        nx, ny = abs_pt
        ok = False
        try:
            # UM 鼠标走能力层的拟人化移动（换向惯性/枢轴 + 右偏对数正态分段），
            # 与脚本 ms.move_to_screen 共用同一套实现，避免两条链路各演各的。
            # 鼠标增强算法（min-jerk/两阶段/贝塞尔/Fitts/OU）默认关闭，由
            # key_config 的 um_* 字段开启；目标尺寸没有可靠来源时 Fitts 内部兜底。
            _um = _human_mouse_cfg()
            ok = self.core.move_to_screen(
                int(point[0]), int(point[1]), rect, frame_size,
                human=True, lognorm=True,
                min_jerk=bool(_um.get("um_min_jerk")),
                ballistic=bool(_um.get("um_ballistic")),
                bezier=bool(_um.get("um_bezier")),
                curvature_slow=bool(_um.get("um_curvature_slow")),
                ou_noise=bool(_um.get("um_ou_noise")),
                ou_tau_s=_um_float(_um, "um_ou_tau_s", 0.08),
                ou_gain=_um_float(_um, "um_ou_gain", 0.05),
                fitts=bool(_um.get("um_fitts")),
                fitts_a=_um_float(_um, "um_fitts_a", 0.10),
                fitts_b=_um_float(_um, "um_fitts_b", 0.06),
                # 起点=上次转发的最终落点：保证连续两次 OBS 移动轨迹衔接，不瞬移
                start_xy=self._remote_pos)
            if ok and action == "CLICK":
                # 主程序转发经串口发往远端：点击也强制走物理串口（不受输入后端影响）
                self.core.physical_click_human("left", lognorm=True)
        except (Exception, BaseException) as exc:  # noqa: BLE001 - 串口异常（含 PhysicalOutputLost）只记日志，不打断接收
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            ok = False
            now = time.monotonic()
            if now - self._forward_err_at >= 5.0:
                self._forward_err_at = now
                self.log.emit(
                    f"[转发] 主程序串口发送失败：{type(exc).__name__}: {exc}")
        if ok:
            with self._lock:
                self._remote_pos = (int(point[0]), int(point[1]))
                self._remote_pos_ts = time.time()
        self._traj_append(data, {
            "backend": "main-serial", "model_from": None, "delta": None,
            "send": {"abs": [nx, ny], "screen_point": [int(point[0]), int(point[1])]},
            "gain": None, "action": action, "ok": bool(ok)},
            False, "" if ok else "串口发送失败", gen)

    # -------------------------- 小游戏点击预热 -------------------------- #
    @staticmethod
    def _round_key(data: dict[str, Any]) -> tuple[int, int]:
        try:
            game_number = int(data.get("game_number") or 0)
        except (TypeError, ValueError):
            game_number = 0
        try:
            round_id = int(data.get("round_id") or 0)
        except (TypeError, ValueError):
            round_id = 0
        return game_number, round_id

    def _prewarm_exclusion_boxes(self, data: dict[str, Any]) -> list[tuple[float, float, float, float]]:
        """收集本帧能识别到的图形/按钮/对话框外框（窗口客户区像素）。"""
        boxes: list[tuple[float, float, float, float]] = []
        layout = data.get("layout")
        if isinstance(layout, dict):
            for key in ("stage", "window"):
                box = _as_box(layout.get(key))
                if box:
                    boxes.append(box)
            buttons = layout.get("buttons")
            if isinstance(buttons, list):
                for item in buttons:
                    box = _as_box(item)
                    if box:
                        boxes.append(box)
        track = data.get("shape_track")
        if isinstance(track, dict):
            box = _as_box(track)
            if box is None:
                try:
                    cx = float(track.get("x"))
                    cy = float(track.get("y"))
                    r = PREWARM_SHAPE_HALF
                    box = (cx - r, cy - r, cx + r, cy + r)
                except (TypeError, ValueError):
                    box = None
            if box:
                boxes.append(box)
            roi = _as_box(track.get("dialog_roi"))
            if roi:
                boxes.append(roi)
        for key in ("candidates", "answer_windows"):
            items = data.get(key)
            if isinstance(items, list):
                for item in items:
                    box = _as_box(item)
                    if box:
                        boxes.append(box)
        return boxes

    def _pick_prewarm_client_point(self, width: int, height: int,
                                   boxes: list[tuple[float, float, float, float]]):
        """在窗口内挑一个不与任何图形/按钮重叠的空白点；找不到返回 None。"""
        lo_x, hi_x = PREWARM_EDGE_MARGIN, max(PREWARM_EDGE_MARGIN, width - PREWARM_EDGE_MARGIN)
        lo_y, hi_y = PREWARM_EDGE_MARGIN, max(PREWARM_EDGE_MARGIN, height - PREWARM_EDGE_MARGIN)

        def usable(x: int, y: int) -> bool:
            if not (lo_x <= x <= hi_x and lo_y <= y <= hi_y):
                return False
            for x1, y1, x2, y2 in boxes:
                if (x1 - PREWARM_BOX_MARGIN <= x <= x2 + PREWARM_BOX_MARGIN
                        and y1 - PREWARM_BOX_MARGIN <= y <= y2 + PREWARM_BOX_MARGIN):
                    return False
            return True

        with self._lock:
            base = self._prewarm_click
        base = (int(base[0]), int(base[1]))
        if usable(*base):
            return base

        # 配置点被图形/按钮占住或超出窗口：按距离从近到远找附近的空白点
        radius = (40, 80, 120, 160, 200, 260, 320, 400)
        steps = ((1, 0), (-1, 0), (0, 1), (0, -1),
                 (1, 1), (1, -1), (-1, 1), (-1, -1))
        candidates: list[tuple[int, int]] = []
        for r in radius:
            for dx, dy in steps:
                candidates.append((base[0] + dx * r, base[1] + dy * r))
        # 兜底：窗口内均匀网格（顶部/底部/左右留白带都在其中）
        for fx in (0.06, 0.25, 0.5, 0.75, 0.94):
            for fy in (0.05, 0.2, 0.5, 0.8, 0.95):
                candidates.append((int(width * fx), int(height * fy)))

        seen: set[tuple[int, int]] = set()
        for x, y in candidates:
            if (x, y) in seen:
                continue
            seen.add((x, y))
            if usable(x, y):
                return x, y
        return None

    def _prewarm_click_moonlight(self, x: int, y: int, anchor):
        """Moonlight 下用相对位移把光标送到空白点，再发一次左键 down+up。"""
        with self._lock:
            gain = max(0.20, min(5.0, float(self._gain or 1.0)))
        if anchor is None:
            return False, "无远端光标参考（本局尚无跟随目标），未做盲跳", {"delta": None, "send": None, "gain": None}
        # 增益还是默认 1.0 时按保守值发送：实际位移只会比预估少，不会冲出窗口
        if abs(gain - 1.0) <= 0.05:
            use_gain = PREWARM_FALLBACK_GAIN
            gain_note = f"增益未标定，按保守 {use_gain:.2f} 发送（只欠不过）"
        else:
            use_gain = gain
            gain_note = f"增益={gain:.2f}"
        ax, ay = int(anchor[0]), int(anchor[1])
        dx, dy = int(x) - ax, int(y) - ay
        send_x = int(round(dx / use_gain))
        send_y = int(round(dy / use_gain))
        with self.core.local_input():
            if send_x or send_y:
                self.core.move_by(send_x, send_y)
            self.core.click("left", human=True, lognorm=True)
        return True, (f"起始=({ax},{ay}) delta=({dx},{dy}) "
                      f"发送=({send_x},{send_y}) {gain_note}"), {
            "start": [ax, ay], "delta": [int(dx), int(dy)],
            "send": [int(send_x), int(send_y)], "gain": float(use_gain),
            "gain_note": gain_note}

    def set_cursor_probe(self, fn) -> None:
        """注入“画面实测光标”快照函数（宿主实现，返回 dict 或 None）。"""
        with self._lock:
            self._cursor_probe_fn = fn

    def _read_cursor_probe(self):
        with self._lock:
            fn = self._cursor_probe_fn
        if fn is None:
            return None
        try:
            probe = fn()
        except Exception:  # noqa: BLE001 - 取证/对齐失败不能影响动作执行
            return None
        return probe if isinstance(probe, dict) else None

    def _probe_init_pos(self, probe):
        """校验画面实测样本能否作为首帧模型起点；返回 (screen, 原因)。

        只接受本局、够新、分数够高的样本；否则返回 None + 可读原因，
        由调用方退回归零，绝不拿模型值冒充真实位置。
        """
        if not probe:
            return None, "没有画面光标样本"
        if not probe.get("ok") or not probe.get("screen"):
            return None, str(probe.get("reason") or "画面里未定位到光标")
        key = self._traj_key
        if key is not None and probe.get("key") != list(key):
            return None, f"样本局号不匹配（样本={probe.get('key')} 当前={list(key)}）"
        try:
            age = time.time() - float(probe.get("wall") or 0.0)
            score = float(probe.get("score") or 0.0)
        except (TypeError, ValueError):
            return None, "样本字段无效"
        stable = bool(probe.get("stable"))
        limit = CURSOR_PROBE_STABLE_S if stable else CURSOR_PROBE_FRESH_S
        if score < CURSOR_PROBE_MIN_SCORE:
            return None, f"匹配分数不足（score={score:.2f}）"
        if age > limit:
            return None, (f"样本过旧（age={age * 1000:.0f}ms，"
                          f"{'稳定样本' if stable else '单帧样本'}上限="
                          f"{limit * 1000:.0f}ms）")
        try:
            return (float(probe["screen"][0]), float(probe["screen"][1])), ""
        except (TypeError, ValueError, IndexError):
            return None, "样本坐标无效"

    def _send_move(self, dx: int, dy: int) -> None:
        """发一次相对位移，与上一次至少间隔 MOUSE_SEND_MIN_GAP_S。

        首帧连发会把 UM 的帧积压在管道里；排空时若 0ms 连发，Moonlight/远端
        指针会把 10px 事件放大到 ~40px（实测），模型按 23px 估计就会冲过头。
        """
        if not (dx or dy):
            return
        wait = self._last_move_send_at + MOUSE_SEND_MIN_GAP_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        with self.core.local_input():
            self.core.move_by(dx, dy)
        self._last_move_send_at = time.monotonic()

    def _clamp_aim(self, x: float, y: float):
        """首帧目标夹进客户区：越界目标物理上到不了，硬追只会让模型跑到画面外。"""
        with self._lock:
            rect = self._client_rect
        if not rect or len(rect) < 4:
            return float(x), float(y), False
        try:
            left, top, w, h = [int(v) for v in rect[:4]]
        except (TypeError, ValueError):
            return float(x), float(y), False
        if w <= 0 or h <= 0:
            return float(x), float(y), False
        ax = min(max(float(x), float(left)), float(left + w - 1))
        ay = min(max(float(y), float(top)), float(top + h - 1))
        return ax, ay, (ax != float(x) or ay != float(y))

    def _send_vector(self, dx: float, dy: float, gain: float):
        """按 ≤10px/段把期望帧位移发出去；返回 (发送总量, 估计实际位移, 段数)。"""
        rem_x, rem_y = float(dx), float(dy)
        total_sx = total_sy = 0
        moved_x = moved_y = 0.0
        steps = 0
        while steps < 96:
            rem = math.hypot(rem_x, rem_y)
            if rem < 1.5:
                break
            s = step_input_for_frame_px(rem)
            if abs(gain - 1.0) > 0.05:
                s = min(MOUSE_STEP_MAX_IN, s * gain)
            ux, uy = rem_x / rem, rem_y / rem
            psx, psy = int(round(s * ux)), int(round(s * uy))
            if not (psx or psy):
                break
            self._send_move(psx, psy)
            total_sx += psx
            total_sy += psy
            steps += 1
            moved = min(rem, step_frame_px(math.hypot(psx, psy)))
            moved_x += ux * moved
            moved_y += uy * moved
            rem_x -= ux * moved
            rem_y -= uy * moved
        return [int(total_sx), int(total_sy)], [moved_x, moved_y], steps

    def _wait_probe_after(self, min_wall: float, timeout: float, key):
        """等一张“本次位移之后”的画面光标样本；没有就返回原因。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        last = "等待画面光标新样本超时"
        while True:
            probe = self._read_cursor_probe()
            if probe:
                if not probe.get("ok") or not probe.get("screen"):
                    last = ("画面里未定位到光标（%s）"
                            % (probe.get("reason") or "分数不足"))
                elif key is not None and probe.get("key") != list(key):
                    last = "样本局号不匹配"
                else:
                    try:
                        wall = float(probe.get("wall") or 0.0)
                        score = float(probe.get("score") or 0.0)
                    except (TypeError, ValueError):
                        last = "样本字段无效"
                    else:
                        if wall < min_wall:
                            last = "还没拿到本次位移之后的新样本（串流延迟）"
                        elif time.time() - wall > 0.8:
                            last = "样本过旧"
                        elif score < CURSOR_PROBE_MIN_SCORE:
                            last = f"匹配分数不足（{score:.2f}）"
                        else:
                            return probe, ""
            if time.monotonic() >= deadline:
                return None, last
            time.sleep(0.01)

    def _align_first_frame(self, aim, gain: float, key, sent_wall: float,
                           start_pos=None, burst_dist: float = 0.0) -> dict:
        """首帧连发后的闭环校验：实测残差 → 修正 → 再测，直到 ≤7px 或到上限。

        只做首帧；不改增益表。返回给轨迹的记录字段。模型在每个“实测点”直接
        对齐到真实光标；发出修正但还没来得及复测时，模型按“实测点 + 估计位移”
        更新。
        """
        info: dict[str, Any] = {
            "done": False, "tries": 0, "checked": 0, "steps": [],
            "residual": None, "reason": "",
        }
        now_probe = self._read_cursor_probe()
        if not (now_probe and now_probe.get("ok") and now_probe.get("screen")):
            info["reason"] = ("画面未定位到光标：%s"
                              % ((now_probe or {}).get("reason") or "no_probe"))
            return info

        prev_abs = None
        since = float(sent_wall)
        for attempt in range(1, ALIGN_MAX_TRIES + 1):
            probe, why = self._wait_probe_after(since + ALIGN_SETTLE_S,
                                                ALIGN_SAMPLE_TIMEOUT_S, key)
            if probe is None:
                info["reason"] = why
                return info
            try:
                sx = float(probe["screen"][0])
                sy = float(probe["screen"][1])
            except (TypeError, ValueError, IndexError):
                info["reason"] = "样本坐标无效"
                return info
            info["checked"] = attempt
            # 首帧样本还停在起点：多半是串流延迟，不能把它当落点再推一次
            if (attempt == 1 and start_pos is not None and burst_dist > 80.0
                    and math.hypot(sx - float(start_pos[0]),
                                   sy - float(start_pos[1])) < 12.0):
                info["reason"] = "首帧样本仍是起点（画面滞后），跳过校验"
                return info
            rx, ry = sx - float(aim[0]), sy - float(aim[1])
            info["residual"] = [round(rx, 1), round(ry, 1)]
            res_abs = math.hypot(rx, ry)
            # 实测点就是真实光标：模型先对齐到它
            with self._lock:
                self._remote_pos = (sx, sy)
            if res_abs <= ALIGN_TOL_PX:
                info["done"] = True
                info["reason"] = "ok"
                return info
            if attempt >= ALIGN_MAX_TRIES:
                info["reason"] = f"达到复测上限（{ALIGN_MAX_TRIES} 次）"
                return info
            if res_abs > ALIGN_MAX_CORRECTION_PX:
                info["reason"] = (f"残差过大（{res_abs:.0f}px，疑似误匹配或首帧未动），"
                                  "只把模型对齐到实测点，不再追发")
                return info
            # 上一轮修正后残差没有变小：样本没跟上或游戏在动光标，不再叠加修正
            if prev_abs is not None and res_abs >= prev_abs - 2.0:
                info["reason"] = "修正后残差未收敛（疑似画面滞后），停止叠加"
                return info
            prev_abs = res_abs
            _sent, moved, steps = self._send_vector(-rx, -ry, gain)
            if steps == 0:
                info["reason"] = "修正位移不足 1px，无法继续修正"
                return info
            info["steps"].append([round(rx, 1), round(ry, 1)])
            info["tries"] += 1
            # 发出修正、尚未复测：模型按“实测点 + 估计位移”更新（下一轮实测覆盖）
            with self._lock:
                self._remote_pos = (sx + moved[0], sy + moved[1])
            since = time.time()
        return info

    def _execute_moonlight(self, action: str, x: int, y: int,
                           probe: dict[str, Any] | None = None) -> dict[str, Any]:
        """用“远端光标”模型把绝对目标换算成分段相对位移。

        第一帧模型未知，优先用**画面实测光标**初始化：小游戏里相对 -4000
        不一定真能压到客户区左上角（游戏可能自己移动/限制光标），假设角点会
        留下整局恒定的偏差。实测样本够新、分数够高时直接以它为模型起点；没有
        可用样本才回退到“归零到客户区左上角”。
        初始化后按 4ms 间隔、每段 ≤10px 连发，一次送到当帧目标（否则首帧只走
        一段 ~23px，进入小游戏要 1s 才追上）。
        连发期间管道里积压的帧是“更新的目标”，连发结束后按同样的最小间隔继续
        排空追赶，不能跳过；最小间隔保证 10px 事件不会被加速到 ~40px。
        之后每帧 delta = 目标 - 模型，单次最多发 10px，并按实测表把期望帧位移
        反查成输入量；模型按“估计实际走了多少”推进，剩余量下一帧继续，避免大
        位移被指针加速度放大后冲过头。每帧仍从绝对目标重算，误差不会累加。

        返回本帧的位移明细（轨迹落盘用），不影响原有执行逻辑。
        """
        with self._lock:
            pos = self._remote_pos
            gain = max(0.20, min(5.0, float(self._gain or 1.0)))
        info: dict[str, Any] = {
            "backend": "moonlight", "gain": float(gain), "first": False,
            "model_from": list(pos) if pos else None,
            "delta": None, "send": None, "init": "none",
        }
        first = pos is None
        was_first = first
        dx = dy = sx = sy = 0
        steps = 0
        est_x = est_y = 0
        origin = None
        with self._lock:
            rect = self._client_rect
        if rect and len(rect) >= 2:
            try:
                # 相对 -4000 会被远端系统夹在屏幕左上角，模型就落在客户区原点
                origin = (float(rect[0]), float(rect[1]))
            except (TypeError, ValueError, IndexError):
                origin = None
        init_mode = "none"
        first_aim = False
        if first:
            probe_pos, probe_reason = self._probe_init_pos(probe)
            if probe_pos is not None:
                # 画面实测优先：小游戏里归零未必落在角点，直接用看到的光标位置
                self._remote_pos = probe_pos
                pos = probe_pos
                first = False
                init_mode = "probe"
                first_aim = True
                info["probe_reason"] = ""
            elif origin is not None:
                # 没有可用实测样本：回退到归零到客户区左上角
                self._send_move(-4000, -4000)
                self._remote_pos = origin
                pos = origin
                first = False
                init_mode = "zero"
                first_aim = True
                info["probe_reason"] = probe_reason
            else:
                self._remote_pos = (x, y)
                init_mode = "target"
                info["probe_reason"] = probe_reason
        info["init"] = init_mode
        aim_x, aim_y = float(x), float(y)
        target_clamped = False
        if first_aim:
            aim_x, aim_y, target_clamped = self._clamp_aim(aim_x, aim_y)
        info["target_clamped"] = bool(target_clamped)
        handled_first = False
        align_info: dict[str, Any] | None = None
        if first_aim and action != "CLICK":
            mx, my = pos
            dx, dy = aim_x - mx, aim_y - my
            dist = math.hypot(dx, dy)
            if dist > 20.0:
                # 首次定位：一次把光标送到目标。实测 3ms 间隔连发与 20ms 的
                # 单事件增益一致（23.0px/10px 事件），而 0ms 连发会被加速到
                # 40.6px/事件；所以用 4ms 间隔、每段仍 ≤10px。
                # 不这样做的话，首帧只走一段（~23px），进入小游戏要 1s 才追上，
                # 用户看到的就是“刚进来那一下绿圈和鼠标不在一起”。
                per_seg = MOUSE_STEP_CAL[-1][1] * 0.9
                max_segments = min(96, max(2, int(math.ceil(dist / per_seg)) + 2))
                rem_x, rem_y = float(dx), float(dy)
                px, py = mx, my
                for _ in range(max_segments):
                    rem = math.hypot(rem_x, rem_y)
                    if rem < 1.5:
                        break
                    s = step_input_for_frame_px(rem)
                    if abs(gain - 1.0) > 0.05:
                        s = min(MOUSE_STEP_MAX_IN, s * gain)
                    psx = int(round(s * rem_x / rem))
                    psy = int(round(s * rem_y / rem))
                    if not (psx or psy):
                        break
                    self._send_move(psx, psy)
                    sx += psx
                    sy += psy
                    steps += 1
                    moved = step_frame_px(math.hypot(psx, psy))
                    if moved > rem:
                        moved = rem
                    px += rem_x / rem * moved
                    py += rem_y / rem * moved
                    rem_x -= rem_x / rem * moved
                    rem_y -= rem_y / rem * moved
                    self._remote_pos = (px, py)
                est_x = int(round(px - mx))
                est_y = int(round(py - my))
                info["first"] = True
                info["delta"] = [int(dx), int(dy)]
                info["send"] = [int(sx), int(sy)]
                # 连发期间管道里积压的是“更新的目标”（比首帧目标新），
                # 不能跳过：下一帧起按普通分段继续追，正好把这段延迟补回来。
                handled_first = True
                # 落点闭环校验：以画面实测光标为准，残差大就再修一次
                align_info = self._align_first_frame(
                    (aim_x, aim_y), gain, self._traj_key, time.time(),
                    pos, dist)
                info.update({
                    "align_done": align_info["done"],
                    "align_tries": align_info["tries"],
                    "align_checked": align_info["checked"],
                    "align_steps": align_info["steps"],
                    "align_residual": align_info["residual"],
                    "align_reason": align_info["reason"],
                })
        if not first and not handled_first:
            mx, my = pos
            dx, dy = x - mx, y - my
            dist = math.hypot(dx, dy)
            if dist > 0.0:
                ux, uy = dx / dist, dy / dist
                if action == "CLICK":
                    # 点击前分段送到目标附近（每段 ≤10px），再点击。
                    # 段数按距离放宽：首帧归零后可能出现上千像素的点击目标，
                    # 固定 12 段（≈275px）会点在半路，而且模型会被误设为已到位。
                    per_seg = MOUSE_STEP_CAL[-1][1] * 0.9
                    max_segments = min(96, max(12, int(math.ceil(dist / per_seg)) + 2))
                    rem_x, rem_y = float(dx), float(dy)
                    for _ in range(max_segments):
                        rem = math.hypot(rem_x, rem_y)
                        if rem < 1.5:
                            break
                        s = step_input_for_frame_px(rem)
                        if abs(gain - 1.0) > 0.05:
                            s = min(MOUSE_STEP_MAX_IN, s * gain)
                        psx = int(round(s * rem_x / rem))
                        psy = int(round(s * rem_y / rem))
                        if not (psx or psy):
                            break
                        self._send_move(psx, psy)
                        sx += psx
                        sy += psy
                        steps += 1
                        moved = step_frame_px(math.hypot(psx, psy))
                        rem_x -= rem_x / rem * moved
                        rem_y -= rem_y / rem * moved
                        if math.hypot(rem_x, rem_y) >= 1.5:
                            time.sleep(0.012)
                    self._remote_pos = (x, y)
                    est_x, est_y = int(dx), int(dy)
                else:
                    s = step_input_for_frame_px(dist)
                    if abs(gain - 1.0) > 0.05:
                        s = min(MOUSE_STEP_MAX_IN, s * gain)
                    sx = int(round(s * ux))
                    sy = int(round(s * uy))
                    if sx or sy:
                        self._send_move(sx, sy)
                        steps = 1
                        moved = step_frame_px(math.hypot(sx, sy))
                        est_x = int(round(ux * moved))
                        est_y = int(round(uy * moved))
                        nx, ny = mx + ux * moved, my + uy * moved
                        # 估大了就停在目标上，避免模型越过目标来回抖
                        if (x - nx) * dx + (y - ny) * dy < 0:
                            nx, ny = x, y
                        self._remote_pos = (nx, ny)
                    # 四舍五入为 0 时保留模型，下一帧把余量一起带上
            else:
                self._remote_pos = (x, y)

        now = time.monotonic()
        if was_first or now - self._last_model_log >= 1.0:
            self._last_model_log = now
            if was_first:
                clamped = ("，目标越界已夹到 "
                           f"({int(aim_x)},{int(aim_y)})") if info.get("target_clamped") else ""
                if init_mode == "probe":
                    self.log.emit(
                        f"[UGP1] 远端光标：首帧按画面实测初始化 "
                        f"({int(pos[0])},{int(pos[1])})，"
                        + (f"连发 {steps} 段定位到 ({int(aim_x)},{int(aim_y)})"
                           if handled_first else "目标较近，按单段发送")
                        + clamped)
                elif origin is not None:
                    if handled_first:
                        self.log.emit(
                            f"[UGP1] 远端光标：首帧归零到左上角 "
                            f"({int(origin[0])},{int(origin[1])})，"
                            f"连发 {steps} 段定位到 ({int(aim_x)},{int(aim_y)})，"
                            f"未采用画面光标：{info.get('probe_reason') or '无样本'}"
                            + clamped)
                    else:
                        self.log.emit(
                            f"[UGP1] 远端光标：首帧归零到左上角 "
                            f"({int(origin[0])},{int(origin[1])})，目标较近，按单段发送，"
                            f"未采用画面光标：{info.get('probe_reason') or '无样本'}"
                            + clamped)
                else:
                    self.log.emit(
                        f"[UGP1] 远端光标：首帧视作对齐 ({int(aim_x)},{int(aim_y)})"
                        "（缺 client_rect，无法归零），分段发送 ≤10px/段")
                if align_info is not None:
                    if align_info.get("done"):
                        self.log.emit(
                            f"[UGP1] 首帧对齐校验通过：实测 {align_info['checked']} 次、"
                            f"修正 {align_info['tries']} 次，残差 "
                            f"{align_info['residual']} ≤ {ALIGN_TOL_PX:.0f}px"
                            f"（初始化={init_mode}）")
                    else:
                        self.log.emit(
                            f"[UGP1] 首帧对齐未完成：{align_info['reason']}"
                            f"（初始化={init_mode}，实测 {align_info['checked']} 次、"
                            f"修正 {align_info['tries']} 次，最后残差="
                            f"{align_info['residual']}），按当前模型继续跟踪")
            else:
                self.log.emit(
                    f"[UGP1] 远端光标：目标=({x},{y}) delta=({dx},{dy}) "
                    f"发送=({sx},{sy})×{steps}段 估计实际=({est_x},{est_y}) "
                    f"残差=({dx - est_x},{dy - est_y})"
                    "（≤10px/段+分段增益反查）")

        # CLICK 前的位移已经分段发完
        if action == "CLICK":
            with self.core.local_input():
                self.core.click("left", human=True, lognorm=True)
        info["delta"] = [int(dx), int(dy)] if not first else None
        info["send"] = [int(sx), int(sy)] if not first else None
        return info


class Ugp1Tester(QObject):
    """一次性连通测试：完整三步握手 + 读一帧解密，才判定通过。"""

    finished = Signal(bool, str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._running = False

    @property
    def running(self) -> bool:
        return self._running

    def run(self, token_hex: str) -> None:
        token = str(token_hex or "").strip()
        if self._running:
            return
        if not valid_token(token):
            self.finished.emit(False, "配对密钥必须是 64 位 HEX")
            return
        self._running = True
        threading.Thread(target=self._run, args=(token,), daemon=True,
                         name="Ugp1Tester").start()

    def _run(self, token: str) -> None:
        client = SecureIpcClient(token_hex=token)
        stage = "connect"
        ok = False
        message = ""
        try:
            client.connect(timeout_sec=2.5)
            stage = "frame"
            msg_type, data = client.read_frame(timeout_sec=1.5)
            ok = True
            message = (
                "测试通过：三步握手完成，已解密 1 帧"
                f"（type=0x{int(msg_type):02X}, seq={data.get('seq')}, "
                f"running={bool(data.get('running'))}, "
                f"in_minigame={bool(data.get('in_minigame'))}）")
        except Exception as exc:  # noqa: BLE001
            message = classify_connect_error(exc, stage)
        finally:
            try:
                client.close()
            except Exception:
                pass
            self._running = False
        self.finished.emit(ok, message)
