"""脚本侧「二级区域」接口：外层识别区域内的**子区域**。

两级结构
--------
1. 外层区域（outer）：在屏幕上框选的识别范围，屏幕绝对坐标 (x, y, w, h)；
2. 子区域（sub）：在预览画面上用鼠标拖拽出来的矩形，坐标以**外层左上角为
   原点**的画面像素存储。脚本日常读取的是子区域。

数据通道
--------
主进程在区域变化时把状态原子写入 `%TEMP%\\ysd_region.json`
（先写 `.tmp` 再 `os.replace`）。文件里带 `version` 与 `updated_at`：
- 任何一次外层框选 / 子区域改动 / 清除 / 窗口最小化都会让 version +1；
- 脚本每次调用都重新 stat 文件，因此永远拿到最新区域，不会用到过期坐标。

为什么抓图放在脚本进程里做
--------------------------
子区域只是一个屏幕矩形，脚本进程用 mss 直接抓这块屏幕即可：
- 拿到的是**调用那一刻**的画面，不受主进程定时器/冻结影响；
- 主进程不需要把每帧图像跨进程传，延迟低、实现简单；
- 抓图结果里同时返回当时的区域信息，保证像素与矩形是同一时刻的区域。

注意：没有绘制子区域时，所有以子区域为目标的接口都会抛 `RegionError`，
**不会退化成整个外层区域**。
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field

REGION_ENV = "YSD_REGION_FILE"
DEFAULT_PATH = os.path.join(tempfile.gettempdir(), "ysd_region.json")

_publish_lock = threading.Lock()
_publish_version = 0


def region_path() -> str:
    """当前区域文件路径（可用环境变量 YSD_REGION_FILE 覆盖，测试用）。"""
    return os.environ.get(REGION_ENV) or DEFAULT_PATH


def _atomic_write(payload: dict, path: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        last_err: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                if attempt < 4:
                    time.sleep(0.015)
        if last_err is not None:
            raise last_err
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def _finite_floats(vals) -> list[float] | None:
    try:
        out = [float(v) for v in vals]
    except (TypeError, ValueError):
        return None
    if not out or not all(math.isfinite(v) for v in out):
        return None
    return out


def center_in_zone(cx: float, cy: float, rect, margin: float = 0.0) -> bool:
    """公共过滤：点（屏幕绝对坐标）是否落在 rect=(x, y, w, h) 内。

    margin 为向外扩张的像素（默认 0，右/下边界为开区间）。主进程与脚本侧共用
    同一条规则，避免「脚本认为在区域内、界面认为不在」的偏差。
    """
    if not rect:
        return False
    x, y, w, h = (float(v) for v in rect[:4])
    m = float(margin or 0.0)
    return x - m <= cx < x + w + m and y - m <= cy < y + h + m


def union_rect(*rects):
    """多个 (x, y, w, h) 的包围盒；全为空返回 None。"""
    rects = [r for r in rects if r]
    if not rects:
        return None
    x1 = min(int(r[0]) for r in rects)
    y1 = min(int(r[1]) for r in rects)
    x2 = max(int(r[0]) + int(r[2]) for r in rects)
    y2 = max(int(r[1]) + int(r[3]) for r in rects)
    return x1, y1, x2 - x1, y2 - y1


def publish_region(region, reason: str = "", minimized: bool = False,
                   path: str | None = None, image_size=None,
                   sub=None, sub_ratio=None, zones=None, zones_ratio=None,
                   capture=None) -> dict:
    """由主进程调用：发布外层区域 + 命名子区域（me）。

    region:   外层屏幕矩形 (x, y, w, h) 或 None
    sub:      兼容旧接口：默认子区域 (x, y, w, h)，相对外层左上角（不再默认取 monster）
    sub_ratio: 兼容旧接口：默认子区域相对外层的比例
    zones:    {"me": (x, y, w, h)}，**相对外层左上角**的画面像素
    zones_ratio: 同键名的相对比例，用于外层重选后同步换算
    capture:  {"mode": "union"|"split", "rect": (x, y, w, h), "screen": (w, h),
               "window": {...} | None}
              总抓屏区域（屏幕绝对坐标）与抓取方式；window 记录按窗口抓取时的
              句柄 / 标题 / 客户区 / 后端，屏幕模式为 None
    """
    global _publish_version
    path = path or region_path()
    def _clean_rect4(rect) -> tuple[int, int, int, int] | None:
        if not rect:
            return None
        fv = _finite_floats(rect)
        if fv is None or len(fv) < 4:
            return None
        return (int(fv[0]), int(fv[1]), int(fv[2]), int(fv[3]))

    def _clean_size2(sz) -> list[int] | None:
        if not sz:
            return None
        fv = _finite_floats(sz)
        if fv is None or len(fv) < 2:
            return None
        return [int(fv[0]), int(fv[1])]

    outer = _clean_rect4(region)
    sub = _clean_rect4(sub)
    zones = zones or {}
    zones_ratio = zones_ratio or {}

    def _zone_payload(rect) -> dict | None:
        cr = _clean_rect4(rect)
        if not (outer and cr):
            return None
        return {"x": cr[0], "y": cr[1],
                "w": cr[2], "h": cr[3],
                "screen_x": outer[0] + cr[0],
                "screen_y": outer[1] + cr[1]}

    zone_payload = {name: _zone_payload(rect) for name, rect in zones.items()}
    zone_payload = {k: v for k, v in zone_payload.items() if v}

    clean_sub_ratio = _finite_floats(sub_ratio) if (outer and sub and sub_ratio) else None
    clean_zones_ratio: dict[str, list[float]] = {}
    if outer and zones_ratio:
        for k, vals in zones_ratio.items():
            if vals:
                fv = _finite_floats(vals)
                if fv is not None:
                    clean_zones_ratio[k] = fv

    clean_cap_rect = _clean_rect4(capture.get("rect")) if isinstance(capture, dict) else None
    clean_cap_screen = _clean_rect4(capture.get("screen")) if isinstance(capture, dict) else None

    with _publish_lock:
        _publish_version += 1
        payload = {
            "version": _publish_version,
            "updated_at": time.time(),
            "minimized": bool(minimized),
            "reason": reason,
            "image_size": _clean_size2(image_size),
            "outer": ({"x": outer[0], "y": outer[1],
                       "w": outer[2], "h": outer[3]} if outer else None),
            "sub": ({"x": sub[0], "y": sub[1],
                     "w": sub[2], "h": sub[3],
                     "screen_x": outer[0] + sub[0],
                     "screen_y": outer[1] + sub[1]}
                    if (outer and sub) else None),
            "sub_ratio": clean_sub_ratio,
            "zones": zone_payload,
            "zones_ratio": clean_zones_ratio,
            "capture": ({"mode": str(capture.get("mode", "union")),
                         "rect": list(clean_cap_rect) if clean_cap_rect else None,
                         "screen": list(clean_cap_screen) if clean_cap_screen else None,
                         "window": (dict(capture["window"])
                                    if capture.get("window") else None)}
                        if isinstance(capture, dict) else None),
        }
        try:
            _atomic_write(payload, path)
        except (OSError, TypeError, ValueError):
            # 写失败不能影响界面，脚本侧会拿到旧值或"不可用"错误
            pass
    return payload


class RegionError(RuntimeError):
    """区域不可用（未框选 / 未绘制子区域 / 已清除 / 窗口最小化 / 抓图失败）。"""


@dataclass
class RegionInfo:
    """一个矩形区域的完整信息。

    x/y/w/h 为**屏幕绝对坐标**（物理像素）。子区域额外带 local_x/local_y
    （相对外层左上角的画面内坐标）。
    """

    x: int
    y: int
    w: int
    h: int
    version: int
    updated_at: float
    local_x: int = 0
    local_y: int = 0
    outer_rect: tuple[int, int, int, int] | None = field(default=None)
    sub_ratio: tuple[float, float, float, float] | None = field(default=None)
    image_size: tuple[int, int] | None = field(default=None)
    reason: str = ""

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    @property
    def center(self) -> tuple[int, int]:
        """区域中心的屏幕绝对坐标。"""
        return self.x + self.w // 2, self.y + self.h // 2

    @property
    def area(self) -> int:
        return self.w * self.h

    @property
    def age_ms(self) -> float:
        """距离最后一次区域变化过去了多少毫秒。"""
        return max(0.0, (time.time() - self.updated_at) * 1000.0)

    @property
    def local_rect(self) -> tuple[int, int, int, int]:
        """相对外层左上角的画面内坐标 (x, y, w, h)。"""
        return self.local_x, self.local_y, self.w, self.h

    @property
    def screen_rect(self) -> tuple[int, int, int, int]:
        """屏幕绝对坐标 (x, y, w, h)。"""
        return self.x, self.y, self.w, self.h

    def contains(self, x: float, y: float) -> bool:
        """点（屏幕绝对坐标）是否在区域内，右/下边界为开区间。"""
        return self.x <= x < self.right and self.y <= y < self.bottom

    def contains_local(self, lx: float, ly: float) -> bool:
        """点（相对本区域左上角的画面内坐标）是否在区域内。"""
        return 0 <= lx < self.w and 0 <= ly < self.h

    def to_local(self, x: float, y: float) -> tuple[float, float]:
        """屏幕绝对坐标 → 本区域左上角为原点的局部坐标。"""
        return x - self.x, y - self.y

    def to_screen(self, lx: float, ly: float) -> tuple[float, float]:
        """本区域局部坐标 → 屏幕绝对坐标。"""
        return self.x + lx, self.y + ly

    def as_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h,
                "right": self.right, "bottom": self.bottom,
                "center": self.center,
                "local_x": self.local_x, "local_y": self.local_y,
                "local_rect": self.local_rect, "screen_rect": self.screen_rect,
                "outer": self.outer_rect, "sub_ratio": self.sub_ratio,
                "image_size": self.image_size,
                "version": self.version, "updated_at": self.updated_at,
                "age_ms": self.age_ms, "reason": self.reason}

    def __repr__(self) -> str:
        return (f"RegionInfo(screen=({self.x},{self.y},{self.w},{self.h}), "
                f"local=({self.local_x},{self.local_y}), "
                f"version={self.version}, age={self.age_ms:.0f}ms)")


class RegionAPI:
    """注入到脚本命名空间的 `region` 对象（默认操作子区域）。"""

    def __init__(self, path: str | None = None) -> None:
        self._path = path
        self._lock = threading.RLock()
        self._cached_raw: dict | None = None
        self._cached_key = None

    # ------------------------------ 读取 -------------------------------- #
    def _path_now(self) -> str:
        return self._path or region_path()

    def _read_raw(self) -> dict:
        path = self._path_now()
        with self._lock:
            st = None
            last_os_err: OSError | None = None
            for attempt in range(3):
                try:
                    st = os.stat(path)
                    last_os_err = None
                    break
                except PermissionError as exc:
                    last_os_err = exc
                    if attempt < 2:
                        time.sleep(0.01)
                except OSError:
                    self._cached_raw = None
                    self._cached_key = None
                    raise RegionError(
                        f"区域信息不可用：找不到 {path}。"
                        "请确认程序正在运行（旧版本程序不含区域接口）。"
                    ) from None
            if st is None:
                raise RegionError(f"区域信息读取失败（文件被占用）: {last_os_err}") from last_os_err
            key = (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))
            if key != self._cached_key or self._cached_raw is None:
                parsed = None
                last_exc: Exception | None = None
                for attempt in range(3):
                    try:
                        with open(path, "r", encoding="utf-8") as fh:
                            parsed = json.load(fh)
                        last_exc = None
                        break
                    except PermissionError as exc:
                        last_exc = exc
                        if attempt < 2:
                            time.sleep(0.01)
                    except (OSError, ValueError) as exc:
                        last_exc = exc
                        break
                if last_exc is not None:
                    raise RegionError(f"区域信息读取失败（文件损坏）: {last_exc}") from last_exc
                if not isinstance(parsed, dict):
                    self._cached_raw = None
                    self._cached_key = None
                    raise RegionError("区域信息格式无效（根节点不是 JSON 对象）")
                self._cached_raw = parsed
                self._cached_key = key
            return self._cached_raw or {}

    @staticmethod
    def _size_of(rect, what: str) -> tuple[int, int]:
        if not isinstance(rect, dict):
            raise RegionError(f"{what}格式无效，请重新框选或重新绘制。")
        try:
            w, h = int(rect.get("w", 0)), int(rect.get("h", 0))
        except (TypeError, ValueError) as exc:
            raise RegionError(f"{what}尺寸格式无效: {exc}") from exc
        if w <= 0 or h <= 0:
            raise RegionError(f"{what}尺寸无效（w={w}, h={h}），请重新框选或重新绘制。")
        return w, h

    def _info_from(self, raw: dict, rect: dict, local_x: int, local_y: int,
                   outer_rect, sub_ratio) -> RegionInfo:
        w, h = self._size_of(rect, "区域")
        img_size = raw.get("image_size")
        try:
            parsed_img_size = None
            if isinstance(img_size, (list, tuple)) and len(img_size) >= 2:
                parsed_img_size = (int(img_size[0]), int(img_size[1]))
            return RegionInfo(
                x=int(rect["x"]), y=int(rect["y"]), w=w, h=h,
                version=int(raw.get("version", 0)),
                updated_at=float(raw.get("updated_at", 0.0)),
                local_x=int(local_x), local_y=int(local_y),
                outer_rect=outer_rect, sub_ratio=sub_ratio,
                image_size=parsed_img_size,
                reason=str(raw.get("reason", "")),
            )
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise RegionError(f"区域信息字段无效: {exc}") from exc

    def snapshot(self) -> RegionInfo:
        """最新**子区域**信息（RegionInfo）；不可用时抛 RegionError。"""
        raw = self._read_raw()
        if raw.get("minimized"):
            raise RegionError("程序窗口已最小化，当前没有可用的识别区域。请先还原程序窗口。")
        outer = raw.get("outer")
        if not outer or not isinstance(outer, dict):
            reason = raw.get("reason") or "尚未框选识别区域"
            raise RegionError(f"当前没有识别区域：{reason}。请在程序里点「框选屏幕区域」。")
        self._size_of(outer, "外层区域")
        sub = raw.get("sub")
        if not sub or not isinstance(sub, dict):
            raise RegionError(
                "尚未绘制子区域：脚本读取的是外层识别区域内部的子区域，"
                "不会退化为整个外层区域。请在程序左侧预览图上按住鼠标左键拖出子区域。"
            )
        try:
            outer_rect = (int(outer["x"]), int(outer["y"]), int(outer["w"]), int(outer["h"]))
            ratio = raw.get("sub_ratio")
            ratio = tuple(float(v) for v in ratio) if isinstance(ratio, (list, tuple)) and ratio else None
            # sub 里的 x/y 是相对外层的局部坐标，RegionInfo 统一用屏幕绝对坐标
            rect = {
                "x": sub.get("screen_x", outer_rect[0] + int(sub.get("x", 0))),
                "y": sub.get("screen_y", outer_rect[1] + int(sub.get("y", 0))),
                "w": sub.get("w", 0),
                "h": sub.get("h", 0),
            }
            return self._info_from(raw, rect, sub.get("x", 0), sub.get("y", 0),
                                   outer_rect, ratio)
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise RegionError(f"子区域字段无效: {exc}") from exc

    def info(self) -> RegionInfo:
        """别名：最新子区域信息。"""
        return self.snapshot()

    def sub(self) -> RegionInfo:
        """别名：最新子区域信息。"""
        return self.snapshot()

    def outer(self) -> RegionInfo:
        """外层识别区域信息（框选出来的整块屏幕范围）。"""
        raw = self._read_raw()
        if raw.get("minimized"):
            raise RegionError("程序窗口已最小化，当前没有可用的识别区域。请先还原程序窗口。")
        region = raw.get("outer")
        if not region or not isinstance(region, dict):
            reason = raw.get("reason") or "尚未框选识别区域"
            raise RegionError(f"当前没有识别区域：{reason}。请在程序里点「框选屏幕区域」。")
        self._size_of(region, "外层区域")
        try:
            rect = (int(region["x"]), int(region["y"]), int(region["w"]), int(region["h"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise RegionError(f"外层区域字段无效: {exc}") from exc
        return self._info_from(raw, region, 0, 0, rect, None)

    def zone(self, name: str) -> RegionInfo:
        """命名子区域（当前只有 "me"）的屏幕绝对坐标信息。"""
        raw = self._read_raw()
        if raw.get("minimized"):
            raise RegionError("程序窗口已最小化，当前没有可用的识别区域。请先还原程序窗口。")
        outer = raw.get("outer")
        if not outer or not isinstance(outer, dict):
            reason = raw.get("reason") or "尚未框选识别区域"
            raise RegionError(f"当前没有识别区域：{reason}。请在程序里点「框选屏幕区域」。")
        self._size_of(outer, "外层区域")
        zones = raw.get("zones")
        z = zones.get(str(name)) if isinstance(zones, dict) else None
        if not z or not isinstance(z, dict):
            raise RegionError(
                f"尚未绘制 {name} 子区域。请在程序左侧预览图上选中「{name}」后拖拽绘制。"
            )
        try:
            outer_rect = (int(outer["x"]), int(outer["y"]), int(outer["w"]), int(outer["h"]))
            rect = {"x": z.get("screen_x", outer_rect[0] + int(z.get("x", 0))),
                    "y": z.get("screen_y", outer_rect[1] + int(z.get("y", 0))),
                    "w": z.get("w", 0), "h": z.get("h", 0)}
            ratios = raw.get("zones_ratio")
            ratio = ratios.get(str(name)) if isinstance(ratios, dict) else None
            ratio_t = tuple(float(v) for v in ratio) if isinstance(ratio, (list, tuple)) and ratio else None
            return self._info_from(raw, rect, z.get("x", 0), z.get("y", 0),
                                   outer_rect, ratio_t)
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise RegionError(f"{name} 子区域字段无效: {exc}") from exc

    def me(self) -> RegionInfo:
        """me 位置区域（屏幕绝对坐标）。"""
        return self.zone("me")

    def zones(self) -> dict:
        """{name: RegionInfo | None}，未绘制的不抛异常。"""
        out = {}
        for name in ("me",):
            try:
                out[name] = self.zone(name)
            except RegionError:
                out[name] = None
        return out

    def capture_rect(self):
        """子区域包围盒 (x, y, w, h)（屏幕绝对坐标）；没有可用区域时返回 None。

        分域检测下宿主不再把这块整块送检，它只是兼容字段（旧脚本 / 人工核对用）。
        """
        cap = self._read_raw().get("capture") or {}
        rect = cap.get("rect")
        return tuple(int(v) for v in rect) if rect else None

    def capture_mode(self) -> str:
        """兼容字段："union" 或 "split"，描述旧版整块抓屏方式；分域检测不依赖它。"""
        return str((self._read_raw().get("capture") or {}).get("mode", "union"))

    def capture_window(self) -> dict | None:
        """按窗口抓取时的信息 {hwnd, title, client, backend, mode}；屏幕模式返回 None。"""
        win = (self._read_raw().get("capture") or {}).get("window")
        return dict(win) if win else None

    def in_zone(self, x: float, y: float, name: str, margin: float = 0.0) -> bool:
        """点（屏幕绝对坐标）是否在命名子区域内；未绘制该区域返回 False。"""
        try:
            info = self.zone(name)
        except RegionError:
            return False
        return center_in_zone(x, y, info.screen_rect, margin)

    def is_set(self) -> bool:
        """子区域是否已绘制（不抛异常）。"""
        try:
            self.snapshot()
            return True
        except RegionError:
            return False

    def has_sub(self) -> bool:
        """同 `is_set`。"""
        return self.is_set()

    def outer_is_set(self) -> bool:
        """外层区域是否已框选（不抛异常）。"""
        try:
            self.outer()
            return True
        except RegionError:
            return False

    @property
    def version(self) -> int:
        """最新区域版本号（外层/子区域任何变化都会 +1）。"""
        return int(self._read_raw().get("version", 0))

    def changed_since(self, version: int) -> bool:
        """区域是否在给定版本之后发生过变化（脚本可用它避免用过期的框）。"""
        return self.version != int(version)

    def state(self) -> dict:
        """不抛异常的状态快照，用来区分「还在」与「没了」。

        返回 dict：
            ok          子区域当前是否可用（True/False）
            state       "ok" / "no_sub"（未绘制或被清除）/ "no_outer"（未框选）
                        / "minimized"（窗口最小化）/ "no_file"（程序没运行）
                        / "invalid"（尺寸异常）
            version     区域版本号（任何变化 +1）
            updated_at  最后一次变化的时间戳
            info        可用时是 RegionInfo，否则 None
            message     不可用时的可读原因
        注意：不可用时 info 一定是 None，不会把旧坐标当当前值返回。
        """
        def result(ok, state, version, updated_at, info, message):
            return {"ok": ok, "state": state, "version": version,
                    "updated_at": updated_at, "info": info, "message": message}

        try:
            raw = self._read_raw()
        except RegionError as exc:
            return result(False, "no_file", 0, 0.0, None, str(exc))
        try:
            version = int(raw.get("version", 0))
            updated_at = float(raw.get("updated_at", 0.0))
            if not math.isfinite(updated_at):
                updated_at = 0.0
        except (TypeError, ValueError) as exc:
            return result(False, "invalid", 0, 0.0, None, f"区域元信息损坏: {exc}")
        if raw.get("minimized"):
            return result(False, "minimized", version, updated_at, None,
                          "程序窗口已最小化，当前没有可用的识别区域。")
        if not raw.get("outer"):
            reason = raw.get("reason") or "尚未框选识别区域"
            return result(False, "no_outer", version, updated_at, None,
                          f"当前没有识别区域：{reason}。")
        if not raw.get("sub"):
            return result(False, "no_sub", version, updated_at, None,
                          "子区域未绘制或已被清除。")
        try:
            info = self.snapshot()
        except RegionError as exc:
            return result(False, "invalid", version, updated_at, None, str(exc))
        return result(True, "ok", version, updated_at, info, "")

    def wait_for_change(self, version: int | None = None, timeout: float = 10.0,
                        poll: float = 0.05, want: str | None = None) -> dict:
        """阻塞等待子区域发生变化（移动/缩放/清除/最小化），返回 `state()`。

        version: 基准版本；None 表示以调用这一刻的版本为基准。
        want:    可选过滤，"ok" 只等可用状态，"gone" 只等不可用状态；
                 不传则任何版本变化都返回。
        timeout: 超时秒数；超时返回的状态里 timeout=True。
        停止脚本 / F12 会直接终止进程，因此这里的阻塞不会拖住停止流程。
        """
        if version is None:
            try:
                version = int(self._read_raw().get("version", 0))
            except RegionError:
                version = 0
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            status = self.state()
            changed = int(status["version"]) != int(version)
            matched = (want is None
                       or (want == "ok" and status["ok"])
                       or (want == "gone" and not status["ok"])
                       or status["state"] == want)
            if changed and matched:
                status["timeout"] = False
                return status
            if time.monotonic() >= deadline:
                status["timeout"] = True
                return status
            time.sleep(max(0.005, float(poll)))

    # ------------------------------ 抓图 -------------------------------- #
    def capture_with_info(self, target: str = "sub") -> tuple["object", RegionInfo]:
        """抓取区域当前画面，返回 (BGR ndarray, 抓图时的 RegionInfo)。

        target="sub"（默认）抓子区域；target="outer" 抓外层区域。
        """
        info = self.snapshot() if target == "sub" else self.outer()
        try:
            import mss
            import numpy as np
        except Exception as exc:  # 依赖缺失时给出明确原因
            raise RegionError(f"无法抓取区域：缺少 mss/numpy（{exc}）") from exc
        try:
            with mss.mss() as sct:
                shot = sct.grab({"left": info.x, "top": info.y,
                                 "width": info.w, "height": info.h})
                img = np.array(shot)[:, :, :3]  # BGRA -> BGR
        except Exception as exc:
            raise RegionError(
                f"抓取区域失败: {type(exc).__name__}: {exc}。"
                "区域可能不在当前显示器范围内，或屏幕已被锁定/切换。"
            ) from exc
        return img, info

    def capture(self, target: str = "sub") -> "object":
        """抓取区域当前画面，返回 BGR ndarray，形状 (h, w, 3)。"""
        return self.capture_with_info(target)[0]

    def capture_outer(self) -> "object":
        """抓取外层区域当前画面（BGR ndarray）。"""
        return self.capture("outer")

    # ------------------------------ 取色 -------------------------------- #
    def pixel(self, x: int, y: int, local: bool = False,
              target: str = "sub") -> tuple[int, int, int]:
        """取一个点的颜色，返回 (B, G, R)（与 OpenCV 一致）。

        local=False（默认）：x, y 是**屏幕绝对坐标**；
        local=True：x, y 是**该区域左上角为原点**的画面内坐标。
        """
        img, info = self.capture_with_info(target)
        lx, ly = (x, y) if local else info.to_local(x, y)
        if not (0 <= lx < info.w and 0 <= ly < info.h):
            raise RegionError(
                f"点 ({x},{y}) 不在区域内：区域为 x={info.x}, y={info.y}, "
                f"w={info.w}, h={info.h}（local={local}, target={target}）"
            )
        b, g, r = img[int(ly), int(lx), :3]
        return int(b), int(g), int(r)

    def pixel_rgb(self, x: int, y: int, local: bool = False,
                  target: str = "sub") -> tuple[int, int, int]:
        """同 `pixel`，但返回 (R, G, B)。"""
        b, g, r = self.pixel(x, y, local, target)
        return r, g, b

    def mean_color(self, target: str = "sub") -> tuple[int, int, int]:
        """整个区域的平均颜色，返回 (B, G, R)。"""
        img = self.capture(target)
        if getattr(img, "size", 0) == 0:
            raise RegionError("抓取图像为空，无法计算平均颜色")
        b, g, r = img.reshape(-1, 3).mean(axis=0)
        return int(round(b)), int(round(g)), int(round(r))

    def color_ratio(self, color: tuple[int, int, int], tol: int = 30,
                    target: str = "sub") -> float:
        """区域内与 `color`（B, G, R）各通道差都不超过 tol 的像素占比（0~1）。"""
        img = self.capture(target)
        diff = img.reshape(-1, 3).astype("int16") - [int(c) for c in color[:3]]
        mask = (abs(diff) <= int(tol)).all(axis=1)
        return float(mask.mean()) if mask.size else 0.0

    def contains(self, x: float, y: float) -> bool:
        """点（屏幕绝对坐标）是否落在子区域内；无子区域时抛 RegionError。"""
        return self.snapshot().contains(x, y)
