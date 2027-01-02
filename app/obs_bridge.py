"""OBS 脚本桥接：本机 TCP NDJSON 服务端，接收插件指令并执行。

替代原 UGP1 命名管道接收端：OBS 侧（Minigame Shapes Vision 的
「Script Bridge TCP NDJSON」或 obs-lkvm 本地网关客户端）作为 TCP 客户端
连到本机监听端口（默认 ``127.0.0.1:24910``），一行一个 JSON 请求，
一行一个 JSON 应答（单行上限 64 KiB）。

指令集与 ``obs-lkvm`` 本地网关保持一致（见其 python-client/lkvm_control.py）：

* 状态：``ping`` / ``get_status`` / ``auth`` / ``set_mouse_mode`` / ``release_all``
* 租约：``start`` / ``heartbeat`` / ``end``
* 鼠标：``move_px`` / ``move_abs`` / ``move_rel`` / ``mouse_down`` /
  ``mouse_up`` / ``click`` / ``wheel``
* 键盘：``key_down`` / ``key_up`` / ``key_tap`` / ``type_text``

执行复用 :class:`Ugp1Bridge` 的同一套链路：把请求翻译成内部帧后交给
``_handle_frame``，因此拟人化移动、远端增益、状态文件、预览红点、
品红轨迹、帧率提升、企业微信断线提醒都沿用原实现。
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import math
import os
import random
import socket
import threading
import time
from typing import Any

from PySide6.QtCore import Signal

from .coords import content_rect
from .input_api import _rand_lognorm
from .ugp1 import MSG_ENCRYPTED_DATA, MSG_HEARTBEAT
from .ugp1_bridge import Ugp1Bridge, _human_mouse_cfg

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 24910
AUTH_ENV_VAR = "YSD_OBS_BRIDGE_TOKEN"

LEASE_TTL_MIN = 500
LEASE_TTL_MAX = 10_000
LEASE_TTL_DEFAULT = 2_000

MAX_CLIENTS = 8
MAX_LINE = 64 * 1024
ABS_MAX = 32767
CLIENT_IO_TIMEOUT_S = 1.0

_OP_INPUT = {
    "move_px", "move_abs", "move_rel", "mouse_down", "mouse_up",
    "click", "wheel", "key_down", "key_up", "key_tap", "type_text",
}


def _is_loopback_host(host: str) -> bool:
    h = str(host or "").strip().lower()
    if h in ("127.0.0.1", "::1", "localhost"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _clamp_ttl(value: Any) -> int:
    try:
        ttl = int(value)
    except (TypeError, ValueError):
        ttl = LEASE_TTL_DEFAULT
    return max(LEASE_TTL_MIN, min(LEASE_TTL_MAX, ttl))


class ObsBridge(Ugp1Bridge):
    """TCP NDJSON 服务端；Qt 信号与执行链路沿用 :class:`Ugp1Bridge`。"""

    # ESC 后随机移动+点击的实际路径（屏幕坐标点列），供预览识别区痕迹线续画
    esc_trail = Signal(list)

    def __init__(self, core, parent=None, traj_dir: str | None = None) -> None:
        super().__init__(core, parent, traj_dir)
        self._srv: socket.socket | None = None
        self._listen_gen = 0
        self._listening = False
        self._host = DEFAULT_HOST
        self._port = DEFAULT_PORT
        self._auth_token = ""
        self._clients: dict[socket.socket, tuple[str, int]] = {}
        self._authed_clients: set[socket.socket] = set()
        self._clients_lock = threading.RLock()
        self._dispatch_lock = threading.RLock()
        self._lease_lock = threading.RLock()
        self._lease_until = 0.0
        self._lease_game_type = ""
        self._lease_phase = "IDLE"
        self._lease_gen = 0
        self._mouse_mode = "absolute"
        self._seq = 0
        self._action_id = 0
        self._target_rect_fn = None
        self._frame_size: tuple[float, float] | None = None
        self._last_point: tuple[float, float] | None = None
        self._lease_warn_at = 0.0
        # 租约结束后的 ESC 收尾：同一租约只按一次，新租约/停止/交权立即取消
        self._esc_pending = False
        self._esc_cancel = threading.Event()
        # 在途输入动作计数：供主程序把串口交接给脚本前等待在途动作退出
        self._input_state_lock = threading.Lock()
        self._input_active = 0
        self._input_idle = threading.Event()
        self._input_idle.set()
        # ESC 后点击的安全落点区 provider（桌面绝对矩形 [x1,y1,x2,y2] 或 None）
        self._esc_region_fn = None

    def set_esc_region_provider(self, fn) -> None:
        """注入 ESC 后点击的落点区（识别区 ∩ 目标窗口客户区，桌面绝对坐标）。"""
        self._esc_region_fn = fn

    def _begin_input_op(self) -> None:
        with self._input_state_lock:
            self._input_active += 1
            self._input_idle.clear()

    def _end_input_op(self) -> None:
        with self._input_state_lock:
            self._input_active = max(0, self._input_active - 1)
            if self._input_active == 0:
                self._input_idle.set()

    def _cancel_pending_esc(self) -> None:
        """取消在途或睡眠中的租约结束 ESC 线程，避免跨租约或交权后误触。"""
        with self._lease_lock:
            self._lease_gen += 1
            self._esc_pending = False
            self._esc_cancel.set()

    def set_mouse_forward(self, enabled: bool, log: bool = True) -> None:
        if not bool(enabled):
            self._cancel_pending_esc()
        super().set_mouse_forward(enabled, log=log)

    def wait_input_idle(self, timeout: float = 2.0) -> bool:
        """取消待执行 ESC 并等待主程序在途桥接输入结束（交出 COM 口前调用）。"""
        self._cancel_pending_esc()
        return bool(self._input_idle.wait(max(0.0, float(timeout))))

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    @property
    def running(self) -> bool:
        return bool(self._listening)

    def set_target_rect_provider(self, fn) -> None:
        """注入目标窗口客户区矩形 ``[left, top, w, h]``（桌面绝对坐标）。"""
        self._target_rect_fn = fn

    def start(self, host: str = DEFAULT_HOST,
              port: int = DEFAULT_PORT,
              *,
              main_forward: bool = True,
              auth_token: str | None = None) -> bool:
        host = str(host or DEFAULT_HOST).strip() or DEFAULT_HOST
        try:
            port = int(port)
        except (TypeError, ValueError):
            port = DEFAULT_PORT
        if not (1 <= port <= 65535):
            self._set_state("disconnected", "监听端口必须在 1~65535")
            return False
        token = (str(auth_token).strip() if auth_token is not None
                 else os.environ.get(AUTH_ENV_VAR, "").strip())
        if not _is_loopback_host(host) and not token:
            msg = (f"拒绝在非回环地址 {host} 无鉴权监听："
                   f"请仅绑 127.0.0.1 或先设置环境变量 {AUTH_ENV_VAR}")
            self._set_state("disconnected", msg)
            self.log.emit(f"[桥接] {msg}")
            return False
        self.stop("重新监听", release=True, quiet=True)
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((host, port))
            srv.listen(MAX_CLIENTS)
            srv.settimeout(0.5)
        except OSError as exc:
            self._set_state("disconnected", f"监听 {host}:{port} 失败：{exc}")
            self.log.emit(f"[桥接] 监听 {host}:{port} 失败：{exc}")
            return False
        with self._lock:
            self._host, self._port = host, port
            self._auth_token = token
            self._seq = 0
            self._action_id = 0
            self._last_point = None
            # 监听启动：从键鼠转发交接/um_state 恢复最近落点，OBS 首帧不瞬移
            self._restore_remote_pos()
            self._state_running = False
            self._state_in_game = False
            self._state_game_type = ""
        with self._lease_lock:
            self._lease_gen += 1
            self._esc_pending = False
            self._esc_cancel = threading.Event()
        self._srv = srv
        self._listen_gen += 1
        gen = self._listen_gen
        self._stop.clear()
        self._listening = True
        self.set_mouse_forward(bool(main_forward), log=False)
        self._thread = threading.Thread(
            target=self._accept_loop, args=(srv, gen),
            daemon=True, name="ObsBridgeSrv")
        self._thread.start()
        threading.Thread(target=self._lease_loop, args=(gen,), daemon=True,
                         name="ObsBridgeLease").start()
        threading.Thread(target=self._keepalive_loop, args=(gen,),
                         daemon=True, name="ObsBridgeKeep").start()
        self._set_state("listening", f"正在监听 {host}:{port}，等待插件连接")
        auth_hint = "（已启用令牌鉴权）" if token else "（仅限本机回环）"
        self.log.emit(
            f"[桥接] 已开始监听 {host}:{port}（TCP NDJSON{auth_hint}）；"
            "OBS 插件把 Script Bridge Host/Port 指到这里即可")
        return True

    def stop(self, reason: str = "手动断开", release: bool = True,
             quiet: bool = False) -> None:
        self._listening = False
        self._listen_gen += 1
        self._cancel_pending_esc()
        srv = self._srv
        self._srv = None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        with self._clients_lock:
            clients = list(self._clients.items())
            self._clients.clear()
            self._authed_clients.clear()
        for conn, _addr in clients:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        with self._lease_lock:
            self._lease_until = 0.0
            self._lease_game_type = ""
            self._lease_phase = "IDLE"
        super().stop(reason, release=release, quiet=quiet)
        if self.state != "disconnected":
            self._set_state("disconnected", reason)

    # ------------------------------------------------------------------ #
    # 服务端循环
    # ------------------------------------------------------------------ #
    def _accept_loop(self, srv: socket.socket, gen: int) -> None:
        while self._listening and gen == self._listen_gen \
                and not self._stop.is_set():
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._clients_lock:
                if len(self._clients) >= MAX_CLIENTS:
                    try:
                        conn.close()
                    except OSError:
                        pass
                    continue
                self._clients[conn] = (str(addr[0]), int(addr[1]))
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(CLIENT_IO_TIMEOUT_S)
            self.log.emit(f"[桥接] 插件已连接：{addr[0]}:{addr[1]}")
            self._set_state(
                "connected", f"{addr[0]}:{addr[1]} 已连接（共 {len(self._clients)} 路）")
            threading.Thread(target=self._client_loop, args=(conn, addr),
                             daemon=True, name="ObsBridgeCli").start()

    def _client_loop(self, conn: socket.socket, addr) -> None:
        reader = conn.makefile("rb")
        try:
            while self._listening and not self._stop.is_set():
                try:
                    line = reader.readline(MAX_LINE + 1)
                except socket.timeout:
                    continue
                except (OSError, ValueError):
                    break
                if not line:
                    break
                if len(line) > MAX_LINE:
                    self._send(conn, {"ok": False, "error": "line_too_long",
                                      "message": "单行请求超过 64 KiB"})
                    break
                req = self._decode(line)
                if req is None:
                    self._send(conn, {"ok": False, "error": "bad_json",
                                      "message": "请求不是合法 JSON 对象"})
                    continue
                try:
                    with self._dispatch_lock:
                        resp = self._dispatch(req, addr, conn=conn)
                except Exception as exc:  # noqa: BLE001 - 单条指令失败不断连接
                    self.log.emit(
                        f"[桥接] 指令 {req.get('op')!r} 执行失败："
                        f"{type(exc).__name__}: {exc}")
                    resp = self._err(req, "internal_error", str(exc))
                if resp is not None:
                    self._send(conn, resp)
        finally:
            try:
                reader.close()
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            with self._clients_lock:
                self._clients.pop(conn, None)
                self._authed_clients.discard(conn)
                left = len(self._clients)
            self.log.emit(f"[桥接] 插件已断开：{addr[0]}:{addr[1]}")
            if self._listening:
                self._set_state(
                    "listening" if left == 0 else "connected",
                    f"{self._host}:{self._port} 监听中（{left} 路连接）")
                if left == 0:
                    self._end_lease("插件断开", release=True)

    @staticmethod
    def _decode(line: bytes) -> dict[str, Any] | None:
        try:
            obj = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return None
        return obj if isinstance(obj, dict) else None

    @staticmethod
    def _send(conn: socket.socket, obj: dict[str, Any]) -> None:
        try:
            conn.sendall(
                (json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
                 + "\n").encode("utf-8"))
        except OSError:
            pass

    def _is_client_authed(self, conn: socket.socket | None) -> bool:
        if not self._auth_token:
            return True
        if conn is None:
            return False
        with self._clients_lock:
            return conn in self._authed_clients

    # ------------------------------------------------------------------ #
    # 指令分发
    # ------------------------------------------------------------------ #
    def _dispatch(self, req: dict[str, Any], _addr,
                  conn: socket.socket | None = None) -> dict[str, Any] | None:
        op = str(req.get("op") or "").strip().lower()
        noreply = bool(req.get("noreply")) and op in _OP_INPUT
        if op == "ping":
            return self._ok(req, **self._health())
        if op == "auth":
            if not self._auth_token:
                return self._ok(req, auth_required=False)
            provided = str(req.get("token") or req.get("secret") or "").strip()
            if provided and hmac.compare_digest(provided, self._auth_token):
                if conn is not None:
                    with self._clients_lock:
                        self._authed_clients.add(conn)
                return self._ok(req, auth_required=True, authenticated=True)
            return self._err(req, "unauthorized", "鉴权令牌无效")
        if not self._is_client_authed(conn):
            return None if noreply else self._err(
                req, "unauthorized", "请先执行 auth 完成鉴权")

        with self._lease_lock:
            # 与 obs-lkvm 一致：接管会话期间任意输入指令都自动续期，
            # 避免插件心跳偶发延迟时误判租约过期。
            if op in _OP_INPUT and self._lease_game_type:
                self._lease_until = time.monotonic() + self._lease_ttl_ms / 1000.0

        if op == "get_status":
            resp = self._ok(req, **self._health())
            with self._lease_lock:
                resp.update({
                    "p2_lease_active": self._lease_until > time.monotonic(),
                    "ttl_ms": self._lease_ttl_ms,
                    "game_type": self._lease_game_type,
                    "phase": self._lease_phase,
                    "backend": self._backend_name(),
                    "supports_abs_mouse": True,
                    "supports_rel_mouse": True,
                    "gateway_listening": bool(self._listening),
                })
            return resp
        if op == "set_mouse_mode":
            mode = str(req.get("mode") or "").strip().lower()
            if mode not in ("absolute", "relative"):
                return self._err(req, "bad_mode", "mode 只能是 absolute/relative")
            self._mouse_mode = mode
            return self._ok(req, mouse_mode=mode)
        if op == "start":
            return self._op_start(req)
        if op == "heartbeat":
            with self._lease_lock:
                if self._lease_until > time.monotonic():
                    self._lease_until = time.monotonic() + self._lease_ttl_ms / 1000.0
                    active = True
                else:
                    active = False
            if active:
                self._emit_state("NONE", heartbeat=True)
                return self._ok(req, override_active=True,
                                ttl_ms=self._lease_ttl_ms)
            return self._err(req, "not_active", "没有生效中的接管租约")
        if op == "end":
            self._end_lease(str(req.get("reason") or "插件结束接管"), release=True)
            return self._ok(req)
        if op == "release_all":
            self._release_all()
            return self._ok(req)

        self._begin_input_op()
        try:
            if op == "move_px":
                return self._op_move_px(req, noreply)
            if op == "move_abs":
                return self._op_move_abs(req)
            if op == "move_rel":
                if not self._can_emit_input(require_mouse_output=True):
                    return None if noreply else self._err(req, "forward_disabled", "主程序转发或鼠标输出未启用")
                try:
                    dx = int(float(req.get("dx") or 0))
                    dy = int(float(req.get("dy") or 0))
                except (TypeError, ValueError):
                    return self._err(req, "invalid_point")
                self.core.move_by(dx, dy)
                return None if noreply else self._ok(req)
            if op in ("mouse_down", "mouse_up"):
                if not self._can_emit_input(require_mouse_output=(op == "mouse_down")):
                    return None if noreply else self._err(req, "forward_disabled", "主程序转发或鼠标输出未启用")
                button = str(req.get("button") or "left").strip().lower()
                if op == "mouse_down":
                    self.core.mouse_down(button)
                else:
                    self.core.mouse_up(button)
                return None if noreply else self._ok(req)
            if op == "click":
                return self._op_click(req, noreply)
            if op == "wheel":
                if not self._can_emit_input(require_mouse_output=True):
                    return self._err(req, "forward_disabled", "主程序转发或鼠标输出未启用")
                return self._op_wheel(req)
            if op in ("key_down", "key_up"):
                if not self._can_emit_input(require_mouse_output=False):
                    return None if noreply else self._err(req, "forward_disabled", "主程序转发未启用")
                key = str(req.get("key") or "").strip()
                if not key:
                    return self._err(req, "invalid_key", "缺少 key")
                # 插件侧若发虚拟键码（int），InputCore 只认按键名，明确拒绝不猜
                try:
                    if op == "key_down":
                        self.core.key_down(key)
                    else:
                        self.core.key_up(key)
                except ValueError as exc:
                    return self._err(req, "invalid_key", str(exc))
                return None if noreply else self._ok(req)
            if op == "key_tap":
                if not self._can_emit_input(require_mouse_output=False):
                    return None if noreply else self._err(req, "forward_disabled", "主程序转发未启用")
                keys = req.get("keys")
                if not isinstance(keys, list) or not keys:
                    keys = [req.get("key")]
                names = [str(k) for k in keys if str(k or "").strip()]
                if not names:
                    return self._err(req, "invalid_key", "缺少 key/keys")
                try:
                    if len(names) == 1:
                        self.core.tap(str(names[0]))
                    else:
                        self.core.hotkey(*names)
                except ValueError as exc:
                    return self._err(req, "invalid_key", str(exc))
                return None if noreply else self._ok(req)
            if op == "type_text":
                if not self._can_emit_input(require_mouse_output=False):
                    return None if noreply else self._err(req, "forward_disabled", "主程序转发未启用")
                self.core.type_text(str(req.get("text") or ""))
                return None if noreply else self._ok(req)
            return self._err(req, "unknown_op", f"不支持的指令：{op or '(空)'}")
        finally:
            self._end_input_op()

    # ------------------------------------------------------------------ #
    # 各类指令
    # ------------------------------------------------------------------ #
    def _ok(self, req: dict[str, Any], **extra) -> dict[str, Any]:
        resp = {"ok": True}
        if req.get("id") is not None:
            resp["id"] = req.get("id")
        resp.update(extra)
        return resp

    def _err(self, req: dict[str, Any], code: str,
             message: str = "") -> dict[str, Any]:
        resp = {"ok": False, "error": code, "code": code}
        if message:
            resp["message"] = message
        if req.get("id") is not None:
            resp["id"] = req.get("id")
        return resp

    @property
    def _lease_ttl_ms(self) -> int:
        return int(getattr(self, "_lease_ttl_value", LEASE_TTL_DEFAULT)
                   or LEASE_TTL_DEFAULT)

    @_lease_ttl_ms.setter
    def _lease_ttl_ms(self, value: int) -> None:
        self._lease_ttl_value = _clamp_ttl(value)

    def _health(self) -> dict[str, Any]:
        backend = self._backend_name()
        hid = backend not in ("observe", "none", "")
        with self._lock:
            paused = not bool(self._mouse_output)
        with self._lease_lock:
            active = self._lease_until > time.monotonic()
        return {
            "protocol_version": 1,
            "ts_ns": time.perf_counter_ns(),
            "connected": bool(hid),
            "hid_connected": bool(hid),
            "usb_ready": bool(hid),
            "paused": bool(paused),
            "override_active": bool(active and not paused),
            "mouse_mode": self._mouse_mode,
            "gateway_listening": bool(self._listening),
            "backend": backend,
        }

    def _backend_name(self) -> str:
        try:
            info = self.core.backend_info()
            active = str(info.get("active") or "")
            if active:
                return active
            return str(info.get("requested") or "")
        except Exception:  # noqa: BLE001 - 状态展示不应中断桥接
            pass
        try:
            value = self.core.backend
            return str(value() if callable(value) else value)
        except Exception:  # noqa: BLE001
            return ""

    def _can_emit_input(self, require_mouse_output: bool = False) -> bool:
        """统一输入门控：桥接已停/F12 急停、转发归属已交给脚本、或手动转发接管时严禁碰串口。"""
        if self._stop.is_set() or not self._listening:
            return False
        if not self.main_forward_enabled():
            return False
        if bool(getattr(self.core, "_manual_forward", False)):
            return False
        if require_mouse_output and not self.mouse_output_enabled():
            return False
        return True

    def _op_start(self, req: dict[str, Any]) -> dict[str, Any]:
        ttl = _clamp_ttl(req.get("ttl_ms"))
        phase = str(req.get("phase") or "ACTIVE").strip().upper() or "ACTIVE"
        game_type = str(req.get("game_type") or "").strip()
        if not game_type:
            game_type = "shapes"
        mode = str(req.get("mouse_mode") or "absolute").strip().lower()
        if mode not in ("absolute", "relative"):
            mode = "absolute"
        # 新租约立刻取消上一租约在途或睡眠中的 ESC 收尾线程，绝不跨租约误按 ESC
        self._cancel_pending_esc()
        if self._can_emit_input():
            try:
                self.core.release_all()
            except (Exception, BaseException) as exc:  # noqa: BLE001
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
        with self._lease_lock:
            self._lease_ttl_ms = ttl
            self._lease_until = time.monotonic() + ttl / 1000.0
            self._lease_game_type = game_type
            self._lease_phase = phase
            self._mouse_mode = mode
            self._esc_pending = False       # 新租约：允许下一次结束后按 ESC
        with self._lock:
            # 新租约不清空远端光标模型：恢复上次落点，OBS 首次移动轨迹续接
            self._restore_remote_pos()
            self._last_click_id = 0
            self._seq = 0
        self._emit_state("NONE")
        self.log.emit(
            f"[桥接] 接管开始：game_type={game_type} phase={phase} "
            f"mode={mode} ttl={ttl}ms")
        return self._ok(req, override_active=True, ttl_ms=ttl,
                        mouse_mode=mode, game_type=game_type, phase=phase)

    def _end_lease(self, reason: str, release: bool = True) -> None:
        with self._lease_lock:
            was = self._lease_until > time.monotonic()
            self._lease_until = 0.0
            self._lease_game_type = ""
            self._lease_phase = "IDLE"
            self._lease_gen += 1
            lease_gen = self._lease_gen
        if release:
            self._release_all()
        if was:
            self._emit_state("NONE", running=False)
            self.log.emit(f"[桥接] 接管结束：{reason}")
            # 与脚本侧 UM 收尾一致：指令结束后延迟按一次 ESC（关掉结果弹窗）
            self._schedule_esc(reason, lease_gen)

    # ------------------------------------------------------------------ #
    # 租约结束后的 ESC 收尾（与脚本侧 jc/UM 的收尾行为对齐）
    # ------------------------------------------------------------------ #
    def _esc_aborted(self, lease_gen: int, cancel_ev: threading.Event) -> bool:
        if cancel_ev.is_set() or self._stop.is_set() or not self._can_emit_input():
            return True
        with self._lease_lock:
            if self._lease_gen != lease_gen:
                return True
            if self._lease_until > time.monotonic():
                return True
        return False

    def _schedule_esc(self, reason: str, lease_gen: int | None = None) -> None:
        """租约结束后延迟随机 3.5~6.5s 按一次 ESC（拟人化按住 30~80ms）。

        后台线程执行，不阻塞接收循环；同一租约只按一次，新租约/停止/交权立即取消。
        """
        cfg = _human_mouse_cfg()
        if not bool(cfg.get("bridge_esc_enabled", True)):
            return
        if not self._can_emit_input():
            # 脚本运行中/已急停：收尾由脚本侧 jc 状态机按 um_state 执行（ESC+点击），
            # 主程序不重复按，避免双 ESC 与串口争用。
            return
        with self._lease_lock:
            if lease_gen is None:
                lease_gen = self._lease_gen
            elif lease_gen != self._lease_gen:
                return
            if self._esc_pending:
                return
            self._esc_pending = True
            self._esc_cancel.set()
            cancel_ev = threading.Event()
            self._esc_cancel = cancel_ev
        try:
            _d_pair = cfg.get("bridge_esc_delay_s", [3.5, 6.5])
            _d_lo, _d_hi = float(_d_pair[0]), float(_d_pair[1])
            if _d_hi < _d_lo:
                _d_lo, _d_hi = _d_hi, _d_lo
            delay = _rand_lognorm((_d_lo + _d_hi) / 2.0, 0.35, _d_lo, _d_hi)
            _h_pair = cfg.get("bridge_esc_hold_ms", [55, 110])
            _h_lo, _h_hi = float(_h_pair[0]), float(_h_pair[1])
            if _h_hi < _h_lo:
                _h_lo, _h_hi = _h_hi, _h_lo
            hold_s = _rand_lognorm((_h_lo + _h_hi) / 2.0, 0.35, _h_lo, _h_hi) / 1000.0
        except (TypeError, ValueError, IndexError):
            delay, hold_s = 4.5, 0.075
        threading.Thread(target=self._esc_thread,
                         args=(delay, hold_s, reason, lease_gen, cancel_ev),
                         daemon=True, name="ObsBridgeEsc").start()

    def _wait_esc_sleep(self, seconds: float, lease_gen: int,
                        cancel_ev: threading.Event) -> bool:
        """可被新租约/停止/交权即时唤醒的等待；返回 True 表示已中止。"""
        deadline = time.monotonic() + max(0.0, float(seconds))
        while True:
            if self._esc_aborted(lease_gen, cancel_ev):
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return self._esc_aborted(lease_gen, cancel_ev)
            if cancel_ev.wait(min(0.1, left)):
                return True

    def _esc_thread(self, delay: float, hold_s: float, reason: str,
                    lease_gen: int, cancel_ev: threading.Event) -> None:
        if self._wait_esc_sleep(delay, lease_gen, cancel_ev):
            return
        self._begin_input_op()
        try:
            if self._esc_aborted(lease_gen, cancel_ev):
                return
            # ESC 必须发往远端：强制走物理串口（与 physical_move_abs 同通道），
            # 不按输入后端选择路由，也不回退本机 SendInput（否则 ESC 落到本机前端）。
            sent = False
            try:
                with self._dispatch_lock:
                    if self._esc_aborted(lease_gen, cancel_ev):
                        return
                    sent = bool(self.core.physical_key_down("esc"))
                if not sent:
                    self.log.emit("[桥接] 租约结束 ESC 未发送：物理串口不可用"
                                  "（不退回本机前端）")
                    return
                cancel_ev.wait(max(0.01, hold_s))
            except Exception as exc:
                self.log.emit(f"[桥接] 租约结束后按 ESC 失败："
                              f"{type(exc).__name__}: {exc}")
            finally:
                if sent:
                    try:
                        self.core.physical_key_up("esc")
                    except Exception:
                        pass
            if self._esc_aborted(lease_gen, cancel_ev):
                return
            self.log.emit(f"[桥接] 租约结束（{reason}）→ 已按 ESC（物理串口，"
                          f"拟人化按住 {hold_s * 1000:.0f}ms）")
            # 与脚本侧 UM 收尾一致：让弹窗先关闭再点，避免点到弹窗上（右偏对数正态）
            if self._wait_esc_sleep(
                    _rand_lognorm(0.145, 0.35, 0.10, 0.22),
                    lease_gen, cancel_ev):
                return
            try:
                self._esc_click_after(lease_gen, cancel_ev)
            except Exception as exc:
                self.log.emit(f"[桥接] ESC 后点击失败（不影响收尾）："
                              f"{type(exc).__name__}: {exc}")
        finally:
            self._end_input_op()

    def _esc_click_after(self, lease_gen: int,
                         cancel_ev: threading.Event) -> None:
        """ESC 后点一下：从当前指针位置在识别区内随机走 30~120px 再点左键。

        完全复刻脚本侧 UM 收尾（_um_click_after_esc）：
        - 落点区 = 识别区 ∩ 目标窗口客户区（内缩 margin），拿不到就退回
          当前光标位置点一下（脚本侧同款兜底）；
        - 移动走能力层拟人化 move_to_screen（起点=最近落点模型），
          点击走拟人化 click（反应延迟 + 右偏按住时长）。
        """
        if self._esc_aborted(lease_gen, cancel_ev):
            return
        cfg = _human_mouse_cfg()
        if not bool(cfg.get("bridge_esc_click_enabled", True)):
            return
        rect = self._target_rect()
        # 起点：光标模型（最近一次落点）
        sx = getattr(self.core, "_cursor_x", None)
        sy = getattr(self.core, "_cursor_y", None)
        region = None
        if self._esc_region_fn is not None:
            try:
                r = self._esc_region_fn()
                if r is not None and len(r) >= 4:
                    region = [float(v) for v in r[:4]]
            except Exception:
                region = None
        if region is None or rect is None:
            # 兜底（脚本侧同款）：当前光标位置点一下；无模型位置用客户区中心
            if (sx is None or sy is None) and rect is not None:
                left, top, width, height = [float(v) for v in rect[:4]]
                sx, sy = left + width / 2.0, top + height / 2.0
            with self._dispatch_lock:
                if self._esc_aborted(lease_gen, cancel_ev):
                    return
                self.core.physical_click_human("left", lognorm=True)
            self.log.emit("[桥接] ESC 后补一次左键点击（无识别区，就在当前光标位置）")
            return
        x1, y1, x2, y2 = region
        if sx is None or sy is None:
            sx, sy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        move_px = cfg.get("bridge_esc_click_move_px", [30, 120])
        tries = max(1, int(cfg.get("bridge_esc_click_tries", 8)))
        tx = ty = None
        dist = 0.0
        for _ in range(tries):
            dist = random.uniform(float(move_px[0]), float(move_px[1]))
            angle = random.uniform(0.0, math.tau)
            nx = float(sx) + math.cos(angle) * dist
            ny = float(sy) + math.sin(angle) * dist
            if x1 <= nx <= x2 and y1 <= ny <= y2:
                tx, ty = nx, ny
                break
        if tx is None:
            tx, ty = (x1 + x2) / 2.0, (y1 + y2) / 2.0
            dist = 0.0
        # 采集实际移动路径（含拟人弧线/分段中间点），供预览识别区痕迹线续画
        path = [(float(sx), float(sy))]

        def _sink(px, py):
            path.append((float(px), float(py)))

        with self._dispatch_lock:
            if self._esc_aborted(lease_gen, cancel_ev):
                return
            self.core.move_to_screen(
                int(round(tx)), int(round(ty)), rect, self._frame_size,
                human=True, lognorm=True, start_xy=(float(sx), float(sy)),
                path_sink=_sink)
            path.append((float(tx), float(ty)))
            try:
                self.esc_trail.emit(path)
            except Exception:
                pass
            if self._esc_aborted(lease_gen, cancel_ev):
                return
            self.core.physical_click_human("left", lognorm=True)
        self.log.emit(f"[桥接] ESC 后从 ({float(sx):.0f},{float(sy):.0f}) 随机走 "
                      f"{dist:.0f}px 到 ({tx:.0f},{ty:.0f}) 并点击（识别区内随机移动）")

    def _keepalive_loop(self, gen: int) -> None:
        """租约空闲期间保活 um_state.json（每 0.5s 写一次 running=False）。

        与 UM 持续上报状态帧一致：shapes 租约 end 后桥接不再发帧，2s 后
        um_state 过期，脚本侧 jc 会判成「UM 断线」→ 不按 ESC（要等 30s 宽限，
        期间 F12 就永远不按）。保活让脚本看到「UM 在线且 shapes 已结束」，
        正常走 3.5~6.5s 后按 ESC + 点击。
        """
        while self._listening and gen == self._listen_gen \
                and not self._stop.is_set():
            if self._stop.wait(0.5):
                return
            if not self._listening or gen != self._listen_gen:
                return
            try:
                with self._lease_lock:
                    leased = self._lease_until > time.monotonic()
            except Exception:
                continue
            if leased:
                continue        # 租约生效期由 OBS 帧驱动，不抢写
            try:
                self._keepalive_um_state()
            except Exception:
                continue

    def _keepalive_um_state(self) -> None:
        with self._clients_lock:
            has_clients = bool(self._clients)
        with self._lease_lock:
            game_type = self._lease_game_type or ""
            phase = self._lease_phase or "IDLE"
        data = {
            "running": False,
            "in_minigame": False,
            "game_type": game_type,
            "phase": phase,
        }
        # 仅当至少有 1 路插件连接时才上报 connected=True，避免 0 连接覆盖断线状态
        self._write_um_state(has_clients, "" if has_clients else "等待插件连接",
                             data, MSG_ENCRYPTED_DATA)

    def _lease_loop(self, gen: int) -> None:
        """租约看门狗：超过 ttl_ms 没续期就释放，避免插件异常退出后卡住鼠标。"""
        while self._listening and gen == self._listen_gen \
                and not self._stop.is_set():
            if self._stop.wait(0.1):
                return
            if not self._listening or gen != self._listen_gen:
                return
            with self._lease_lock:
                expired = 0.0 < self._lease_until <= time.monotonic()
                lease_gen = self._lease_gen
                if expired:
                    self._lease_until = 0.0
                    self._lease_gen += 1
                    lease_gen = self._lease_gen
            if not expired:
                continue
            self._release_all()
            with self._dispatch_lock:
                self._emit_state("NONE", running=False)
            now = time.monotonic()
            if now - self._lease_warn_at >= 5.0:
                self._lease_warn_at = now
                self.log.emit("[桥接] 租约超时未续期：已释放全部按键并停止鼠标接管")
            # 租约超时同样按一次 ESC 收尾（与正常 end 一致）
            self._schedule_esc("租约超时", lease_gen)

    def _release_all(self) -> None:
        if not self.main_forward_enabled() or bool(getattr(self.core, "_manual_forward", False)):
            return
        try:
            self.core.release_all()
        except (Exception, BaseException) as exc:  # noqa: BLE001 - 释放失败只记日志
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            self.log.emit(f"[桥接] release_all 失败：{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ #
    # 坐标与帧
    # ------------------------------------------------------------------ #
    def _target_rect(self):
        fn = self._target_rect_fn
        if callable(fn):
            try:
                rect = fn()
            except Exception:  # noqa: BLE001 - 目标窗口异常按未配置处理
                rect = None
            if isinstance(rect, (list, tuple)) and len(rect) >= 4:
                try:
                    left, top, w, h = (float(rect[i]) for i in range(4))
                    if w > 0 and h > 0:
                        return (left, top, w, h)
                except (TypeError, ValueError):
                    pass
        return None

    def _content_box(self, width: float, height: float):
        rect = self._target_rect()
        if rect is None:
            return None
        box = content_rect(list(rect), [width, height])
        if box is None:
            return None
        return box

    def _op_move_px(self, req: dict[str, Any],
                    noreply: bool) -> dict[str, Any] | None:
        try:
            x = float(req.get("x"))
            y = float(req.get("y"))
            width = float(req.get("width") or 0)
            height = float(req.get("height") or 0)
        except (TypeError, ValueError):
            return self._err(req, "invalid_point", "x/y/width/height 必须是数字")
        if not (math.isfinite(x) and math.isfinite(y)
                and math.isfinite(width) and math.isfinite(height)):
            return self._err(req, "invalid_point", "x/y/width/height 必须是有限数字")
        if width <= 0 or height <= 0:
            return self._err(req, "invalid_point", "width/height 必须大于 0")
        box = self._content_box(width, height)
        if box is None:
            return self._err(req, "no_target",
                             "没有可用的目标窗口客户区，无法换算屏幕坐标")
        left, top, cw, ch = box
        sx = left + x / width * cw
        sy = top + y / height * ch
        self._frame_size = (width, height)
        self._last_point = (sx, sy)
        self._emit_state("MOVE", point=(sx, sy),
                         frame=(width, height),
                         client_rect=(left, top, cw, ch))
        return None if noreply else self._ok(req)

    def _op_move_abs(self, req: dict[str, Any]) -> dict[str, Any] | None:
        try:
            ax = float(req.get("x"))
            ay = float(req.get("y"))
        except (TypeError, ValueError):
            return self._err(req, "invalid_point", "x/y 必须是数字")
        if not (math.isfinite(ax) and math.isfinite(ay)):
            return self._err(req, "invalid_point", "x/y 必须是有限数字")
        frame = self._frame_size
        rect = self._target_rect()
        if frame is None or rect is None:
            return self._err(req, "no_target", "尚未收到 move_px，缺少画面尺寸")
        width, height = frame
        box = self._content_box(width, height)
        if box is None:
            return self._err(req, "no_target", "目标窗口客户区不可用")
        left, top, cw, ch = box
        fx = (max(-ABS_MAX, min(ABS_MAX, ax)) + ABS_MAX) / (ABS_MAX * 2.0)
        fy = (max(-ABS_MAX, min(ABS_MAX, ay)) + ABS_MAX) / (ABS_MAX * 2.0)
        sx = left + fx * cw
        sy = top + fy * ch
        self._last_point = (sx, sy)
        self._emit_state("MOVE", point=(sx, sy), frame=frame,
                         client_rect=(left, top, cw, ch))
        return self._ok(req)

    def _op_click(self, req: dict[str, Any],
                  noreply: bool) -> dict[str, Any] | None:
        button = str(req.get("button") or "left").strip().lower()
        try:
            count = max(1, int(req.get("count") or 1))
        except (TypeError, ValueError):
            count = 1
        prev_point = self._last_point
        if req.get("x") is not None and req.get("y") is not None:
            try:
                rx = float(req["x"])
                ry = float(req["y"])
                width = float(req.get("width") or 0)
                height = float(req.get("height") or 0)
            except (TypeError, ValueError):
                return self._err(req, "invalid_point", "x/y/width/height 必须是数字")
            if not (math.isfinite(rx) and math.isfinite(ry)
                    and math.isfinite(width) and math.isfinite(height)):
                return self._err(req, "invalid_point", "x/y/width/height 必须是有限数字")
            if width > 0 and height > 0:
                box = self._content_box(width, height)
                if box is not None:
                    left, top, cw, ch = box
                    self._last_point = (
                        left + rx / width * cw,
                        top + ry / height * ch)
        point = self._last_point
        try:
            hold = req.get("hold_ms")
            hold_s = max(0.0, float(hold)) / 1000.0 if hold is not None else 0.0
        except (TypeError, ValueError):
            hold_s = 0.0
        # 单次左键且有屏幕点且无自定义按住时长：交给 _handle_frame 统一执行
        # （拟人化移动 + 点击、鼠标输出开关、状态文件都在那条链路上）。
        if point is not None and hold_s <= 0 and button == "left" and count == 1:
            self._emit_state("CLICK", point=point)
            return None if noreply else self._ok(req)
        # 非左键 / 连击 / 自定义按住时长 / 无坐标：更新状态并显式执行对应按钮与次数
        self._emit_state("CLICK", point=point, heartbeat=True)
        if not self._can_emit_input(require_mouse_output=True):
            return None if noreply else self._err(req, "forward_disabled", "主程序转发或鼠标输出未启用")
        if point is not None:
            rect = self._target_rect()
            if rect is not None:
                self.core.move_to_screen(
                    int(point[0]), int(point[1]), rect, self._frame_size,
                    human=True, start_xy=prev_point)
        if hold_s > 0:
            self.core.mouse_down(button)
            try:
                self._stop.wait(hold_s)
            finally:
                try:
                    self.core.mouse_up(button)
                except (Exception, BaseException) as exc:
                    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                        raise
            for _ in range(count - 1):
                if not self._can_emit_input(require_mouse_output=True):
                    break
                self.core.click(button)
        else:
            self.core.click(button, count=count)
        return None if noreply else self._ok(req)

    def _op_wheel(self, req: dict[str, Any]) -> dict[str, Any] | None:
        try:
            delta = int(float(req.get("wheel_delta") or req.get("delta") or 0))
        except (TypeError, ValueError):
            return self._err(req, "invalid_point", "wheel_delta 必须是数字")
        if delta == 0:
            return self._ok(req)
        self.core.scroll(delta / 120.0)
        return self._ok(req)

    # ------------------------------------------------------------------ #
    # 内部帧（沿用 Ugp1Bridge 的状态/轨迹/预览链路）
    # ------------------------------------------------------------------ #
    def _emit_state(self, action: str, point=None, frame=None,
                    client_rect=None, running: bool | None = None,
                    heartbeat: bool = False) -> None:
        with self._lease_lock:
            game_type = self._lease_game_type
            phase = self._lease_phase
        with self._lock:
            self._seq += 1
            seq = self._seq
            if action in ("MOVE", "CLICK"):
                self._action_id += 1
                action_id = self._action_id
            else:
                action_id = 0
            if frame is not None:
                self._frame_size = (float(frame[0]), float(frame[1]))
            if point is not None:
                self._last_point = (float(point[0]), float(point[1]))
        if running is None:
            running = True
        data: dict[str, Any] = {
            "seq": seq,
            "running": bool(running),
            "in_minigame": bool(running),
            "game_type": game_type,
            "phase": phase,
            "action": action,
            "action_id": action_id,
        }
        if point is not None:
            data["screen_point"] = [float(point[0]), float(point[1])]
        if client_rect is not None:
            data["client_rect"] = [float(v) for v in client_rect[:4]]
        if self._frame_size is not None:
            data["frame_size"] = [float(self._frame_size[0]),
                                  float(self._frame_size[1])]
        msg_type = MSG_HEARTBEAT if heartbeat else MSG_ENCRYPTED_DATA
        self._handle_frame(msg_type, data)
