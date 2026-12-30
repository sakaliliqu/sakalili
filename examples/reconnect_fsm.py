"""断线重连：缩放边缘模板、两帧确认、登录流程与 Windows DPAPI。"""

from __future__ import annotations

import os
import random
import time
from dataclasses import dataclass

from app.dpapi import protect_password, unprotect_password


# --------------------------------------------------------------------------- #
# 参考图：文件名 state__target.png，例如 disconnected__confirm.png。
# state: disconnected/login_official/login_classic/server/channel/character/
#        start/account_online/map_ready；target: confirm/account/password/login/
#        server/channel/character/start_game/map 等。
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TemplateHit:
    state: str
    target: str
    score: float
    x: int
    y: int
    w: int
    h: int

    @property
    def point(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2


@dataclass(frozen=True)
class Observation:
    state: str
    hits: tuple[TemplateHit, ...] = ()

    def target(self, name: str) -> TemplateHit | None:
        hits = [h for h in self.hits if h.state == self.state and h.target == name]
        return max(hits, key=lambda h: h.score) if hits else None


class EdgeTemplateMatcher:
    """多尺度 Canny 边缘匹配；只有同一状态连续两个不同画面才由控制器确认。"""

    def __init__(self, folder: str, threshold: float = 0.78,
                 scales=(0.75, 1.0, 1.25, 1.5)) -> None:
        self.folder = str(folder or "")
        self.threshold = float(threshold)
        self.scales = tuple(float(s) for s in scales)
        self.templates = []
        self._compiled = []
        self.error = ""
        self.reload()

    def reload(self) -> None:
        self.templates = []
        self._compiled = []
        self.error = ""
        if not self.folder or not os.path.isdir(self.folder):
            return
        try:
            import cv2
            import numpy as np
        except Exception as exc:
            self.error = f"cv2 不可用：{exc}"
            return
        for name in sorted(os.listdir(self.folder)):
            stem, ext = os.path.splitext(name)
            if ext.lower() not in (".png", ".jpg", ".jpeg", ".bmp") or \
                    "__" not in stem:
                continue
            state, target = stem.split("__", 1)
            path = os.path.join(self.folder, name)
            try:
                raw = np.fromfile(path, dtype=np.uint8)
                img = (cv2.imdecode(raw, cv2.IMREAD_GRAYSCALE)
                       if raw.size > 0 else None)
            except Exception:
                img = None
            if img is None or img.size == 0:
                continue
            st = state.strip().lower()
            tg = target.strip().lower()
            self.templates.append((st, tg, img))
            scaled_edges = []
            for scale in self.scales:
                tw = max(4, int(round(img.shape[1] * scale)))
                th = max(4, int(round(img.shape[0] * scale)))
                resized = cv2.resize(img, (tw, th), interpolation=cv2.INTER_AREA)
                tpl_edges = cv2.Canny(resized, 60, 160)
                if np.any(tpl_edges):
                    scaled_edges.append((tw, th, tpl_edges))
            self._compiled.append((st, tg, scaled_edges))

    @staticmethod
    def fingerprint(frame) -> bytes:
        if frame is None:
            return b""
        try:
            import cv2
            gray = (frame if getattr(frame, "ndim", 0) == 2 else
                    cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
            small = cv2.resize(gray, (80, 45), interpolation=cv2.INTER_AREA)
            return small.tobytes()
        except Exception:
            return repr(getattr(frame, "shape", None)).encode("ascii")

    def match(self, frame) -> Observation:
        if frame is None or not self.templates:
            return Observation("")
        import cv2
        import numpy as np

        gray = (frame if getattr(frame, "ndim", 0) == 2 else
                cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
        edges = cv2.Canny(gray, 60, 160)
        hits = []
        compiled = self._compiled
        if len(compiled) != len(self.templates):
            compiled = []
            for state, target, template in self.templates:
                scaled_edges = []
                for scale in self.scales:
                    tw = max(4, int(round(template.shape[1] * scale)))
                    th = max(4, int(round(template.shape[0] * scale)))
                    resized = cv2.resize(template, (tw, th), interpolation=cv2.INTER_AREA)
                    tpl_edges = cv2.Canny(resized, 60, 160)
                    if np.any(tpl_edges):
                        scaled_edges.append((tw, th, tpl_edges))
                compiled.append((state, target, scaled_edges))
            self._compiled = compiled
        for state, target, scaled_edges in compiled:
            best = None
            for tw, th, tpl_edges in scaled_edges:
                if tw > edges.shape[1] or th > edges.shape[0]:
                    continue
                result = cv2.matchTemplate(edges, tpl_edges, cv2.TM_CCOEFF_NORMED)
                _min, score, _loc, loc = cv2.minMaxLoc(result)
                if best is None or score > best[0]:
                    best = (float(score), int(loc[0]), int(loc[1]), tw, th)
            if best is not None and best[0] >= self.threshold:
                score, x, y, tw, th = best
                hits.append(TemplateHit(state, target, score, x, y, tw, th))
        if not hits:
            return Observation("")
        best_state = max(hits, key=lambda h: h.score).state
        return Observation(best_state, tuple(h for h in hits if h.state == best_state))


# --------------------------------------------------------------------------- #
# 控制器：仅由正在运行的脚本调用；active=True 时战斗/巡路必须完全让权。
# --------------------------------------------------------------------------- #
class ReconnectController:
    POLL_S = 0.25
    IDLE_READY_POLL_S = 2.0
    CONFIRM_FRAMES = 2
    LOGIN_STATES = {"login_official", "login_classic"}
    ACTIVE_STATES = LOGIN_STATES | {
        "disconnected", "server", "channel", "character", "start", "account_online"}

    def __init__(self, config: dict, keyboard, mouse, frame_provider,
                 release_inputs, log_fn, matcher=None, map_ready=None,
                 frame_origin=None, sleep_fn=time.sleep) -> None:
        self.config = dict(config or {})
        self.enabled = bool(self.config.get("reconnect_enabled", False))
        self.keyboard = keyboard
        self.mouse = mouse
        self.frame_provider = frame_provider
        self.release_inputs = release_inputs
        self.log = log_fn or (lambda _text: None)
        self.matcher = matcher if matcher is not None else EdgeTemplateMatcher(
            str(self.config.get("reconnect_template_dir") or ""),
            float(self.config.get("reconnect_match_threshold", 0.78)))
        self.map_ready = map_ready
        self.frame_origin = frame_origin or (lambda: (0, 0))
        self.sleep = sleep_fn
        self.active = False
        self.state = ""
        self._candidate = ""
        self._candidate_n = 0
        self._ready_n = 0
        self._last_fingerprint = None
        self._next_poll = 0.0
        self._next_action = 0.0
        self._step = 0
        self._last_missing = ""
        self._password_error_logged = False
        if self.enabled:
            count = len(getattr(self.matcher, "templates", ()) or ())
            self.log(f"[重连] 已启用：模式={self.config.get('reconnect_login_mode', 'auto')}，"
                     f"参考图={count} 个；仅在脚本运行期间接管")
            if not count:
                self.log("[重连] 尚未加载参考图：不会盲点；可依靠地图就绪判据恢复")

    def _release(self, reason: str) -> None:
        try:
            self.release_inputs(reason)
        except Exception as exc:
            self.log(f"[重连] 战斗状态释放异常：{type(exc).__name__}: {exc}")
        try:
            release_all = getattr(self.keyboard, "release_all_keys", None)
            if release_all is not None:
                release_all()
        except Exception as exc:
            self.log(f"[重连] 全键释放异常：{type(exc).__name__}: {exc}")

    def _enter(self, state: str, now: float) -> None:
        if not self.active:
            self.active = True
            self._release("断线/登录页确认，停止战斗与巡路")
            self.log(f"[重连] 两帧确认 {state}：已释放全部输入并接管")
        if state != self.state:
            self.state = state
            self._step = 0
            self._next_action = now + 0.15
            self._last_missing = ""

    def _recover(self, now: float) -> None:
        if not self.active:
            return
        self._release("地图就绪，重连接管结束")
        self.active = False
        self.state = ""
        self._candidate = ""
        self._candidate_n = 0
        self._ready_n = 0
        self._step = 0
        self._next_action = now + 0.5
        self.log("[重连] 地图就绪连续两帧确认：恢复脚本挂机")

    def _allowed(self, state: str) -> bool:
        if state not in self.LOGIN_STATES:
            return True
        mode = str(self.config.get("reconnect_login_mode") or "auto").lower()
        return (mode == "auto" or
                (mode == "official" and state == "login_official") or
                (mode == "classic" and state == "login_classic"))

    @staticmethod
    def _sample(mean: float, lo: float, hi: float) -> float:
        median = mean * pow(2.718281828459045, -0.5 * 0.4 * 0.4)
        for _ in range(8):
            value = median * random.lognormvariate(0.0, 0.4)
            if lo <= value <= hi:
                return value
        return max(lo, min(hi, median * random.lognormvariate(0.0, 0.4)))

    def _tap(self, key: str) -> None:
        self.keyboard.down(key)
        try:
            self.sleep(self._sample(0.075, 0.04, 0.14))
        finally:
            self.keyboard.up(key)

    def _click(self, obs: Observation, target: str) -> bool:
        hit = obs.target(target)
        if hit is None:
            if self._last_missing != target:
                self._last_missing = target
                self.log(f"[重连] {self.state} 缺少参考目标 {target}，不盲点")
            return False
        x, y = hit.point
        try:
            ox, oy = self.frame_origin()
        except Exception:
            ox, oy = (0, 0)
        self.mouse.click_client(int(x + ox), int(y + oy), human=True, lognorm=True)
        self._last_missing = ""
        return True

    def _replace(self, obs: Observation, target: str, text: str) -> bool:
        if not self._click(obs, target):
            return False
        self.keyboard.replace_text(text)
        return True

    def _perform(self, obs: Observation, now: float) -> None:
        state = self.state
        if state == "disconnected":
            if self._click(obs, "confirm"):
                self._next_action = now + 1.5
            return
        if state == "account_online":
            self._tap("enter")
            self.log("[重连] 账号在线提示：已按 Enter，等待重新进入")
            self._next_action = now + 5.0
            return
        if state in self.LOGIN_STATES:
            if self._step == 0:
                account = str(self.config.get("reconnect_account") or "")
                if account and not self._replace(obs, "account", account):
                    return
                self._step = 1
                self._next_action = now + 0.2
                return
            if self._step == 1:
                token = str(self.config.get("reconnect_password_dpapi") or "")
                try:
                    password = unprotect_password(token)
                except Exception as exc:
                    if not self._password_error_logged:
                        self._password_error_logged = True
                        self.log(f"[重连] DPAPI 密码不可用：{type(exc).__name__}；不输入明文")
                    return
                if not password:
                    if not self._password_error_logged:
                        self._password_error_logged = True
                        self.log("[重连] 未配置 DPAPI 密码：停留在登录页，不输入明文")
                    return
                if not self._replace(obs, "password", password):
                    return
                self._step = 2
                self._next_action = now + 0.2
                return
            if self._step >= 2 and self._click(obs, "login"):
                self._step = 3
                self._next_action = now + 8.0
            return
        targets = {"server": "server", "channel": "channel",
                   "character": "character", "start": "start_game"}
        target = targets.get(state)
        if target and self._click(obs, target):
            self._step += 1
            self._next_action = now + (1.0 if state != "character" else 0.6)

    def tick(self, now: float | None = None) -> bool:
        """处理一个新画面；返回 True 表示本帧战斗/巡路必须继续让权。"""
        if not self.enabled:
            return False
        now = time.monotonic() if now is None else float(now)
        if now < self._next_poll:
            return self.active
        # 正常在图内且未处于重连接管状态时，短路跳过整帧抓图与多尺度 Canny，将轮询间隔放宽到 2.0s
        if not self.active and self.map_ready is not None:
            try:
                if bool(self.map_ready()):
                    self._candidate = ""
                    self._candidate_n = 0
                    self._next_poll = now + self.IDLE_READY_POLL_S
                    return False
            except Exception:
                pass
        self._next_poll = now + self.POLL_S
        try:
            frame = self.frame_provider()
        except Exception:
            return self.active
        if frame is None:
            return self.active
        fingerprint = self.matcher.fingerprint(frame)
        self._last_fingerprint = fingerprint
        obs = self.matcher.match(frame)
        state = obs.state if self._allowed(obs.state) else ""
        if not state:
            self._candidate = ""
            self._candidate_n = 0
            if self.active and self.map_ready is not None:
                try:
                    ready = bool(self.map_ready())
                except Exception:
                    ready = False
                self._ready_n = self._ready_n + 1 if ready else 0
                if self._ready_n >= self.CONFIRM_FRAMES:
                    self._recover(now)
            return self.active

        self._ready_n = 0
        if state == self._candidate:
            self._candidate_n += 1
        else:
            self._candidate = state
            self._candidate_n = 1
        if self._candidate_n < self.CONFIRM_FRAMES:
            return self.active
        if state == "map_ready":
            self._recover(now)
            return self.active
        if state not in self.ACTIVE_STATES:
            return self.active
        self._enter(state, now)
        if now >= self._next_action:
            try:
                self._perform(obs, now)
            except Exception as exc:
                self._release("重连动作异常，立即释放输入")
                self._next_action = now + 2.0
                self.log(f"[重连] 动作失败（2s 后重试）：{type(exc).__name__}: {exc}")
        return self.active
