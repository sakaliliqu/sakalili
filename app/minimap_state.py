"""小地图状态的发布（宿主）与读取（脚本）。

宿主每抓一帧就把最新值写进模块内的内存缓存；真正落盘每 40ms 才做一次
（_DIRTY_INTERVAL_S），避免 60fps 采集卡模式下每秒 60 次同步写盘。
脚本侧的 MinimapAPI.snapshot() 本来就是直接 open 文件，40ms 的滞后完全可接受。
"""

from __future__ import annotations

import json
import os
import threading
import time

from .paths import app_dir
from . import shm_ipc as _shm_ipc

STATE_NAME = "minimap_state.json"


# --------------------------------------------------------------------------- #
# 共享内存主通道 + 降频写盘兜底：高频帧直写 SHM（<0.1ms），JSON 仅 1s 冷备
# --------------------------------------------------------------------------- #
_DIRTY_INTERVAL_S = 0.015       # SHM 不可用时的纯文件写盘最小间隔（秒）
_JSON_BACKUP_INTERVAL_S = 1.0   # 显式开启 YSD_JSON_BACKUP=1 时的 JSON 冷备间隔（秒）
_JSON_BACKUP_ENABLED = os.environ.get("YSD_JSON_BACKUP", "").strip().lower() in ("1", "true", "yes", "on")
_last_flush_at: dict[str, float] = {}   # key=完整路径, value=上次真正写盘的 monotonic
_pending: dict[str, dict] = {}           # key=完整路径, value=最近一次待写 payload


def state_path() -> str:
    return os.path.join(app_dir(), STATE_NAME)


# ---- 小地图帧率需求（脚本 → 宿主，单向） ---- #
# 脚本按当前状态（爬绳/切层/站桩/jc）把需要的帧率写进 runtime_demand.json，
# 宿主每帧读取后动态调整小地图 CV 的调用间隔。
DEMAND_NAME = "runtime_demand.json"
_DEMAND_CACHE: dict = {"at": 0.0, "hz": 25.0, "raw": None, "shm_seq": None}


def demand_path() -> str:
    return os.path.join(app_dir(), DEMAND_NAME)


def _reject_json_constant(const: str):
    raise ValueError(f"非法 JSON 浮点常量: {const}")


_WRITE_LOCK = threading.Lock()


def _raw_ts(raw: dict | None) -> float:
    if not isinstance(raw, dict):
        return -1.0
    try:
        return float(raw.get("updated_at") or raw.get("ts") or 0.0)
    except (TypeError, ValueError):
        return -1.0


def _read_demand_raw(default_hz: float = 25.0) -> dict:
    """读需求状态原始 dict（优先 SHM，0.2s 缓存，SHM 不可用时回退 JSON）；缺失/损坏返回空 dict。"""
    now = time.monotonic()
    cached = _DEMAND_CACHE.get("raw")
    if cached is not None and now - float(_DEMAND_CACHE.get("at") or 0.0) < 0.2:
        return cached
    raw: dict = {}
    dpath = demand_path()
    shm_hit = False
    try:
        got_shm = _shm_ipc.read_channel(dpath, last_seq=_DEMAND_CACHE.get("shm_seq"))
        if got_shm is not None:
            seq, got_data = got_shm
            if got_data is _shm_ipc.UNCHANGED and isinstance(cached, dict):
                _DEMAND_CACHE["at"] = now
                return cached
            if isinstance(got_data, dict):
                _DEMAND_CACHE["shm_seq"] = seq
                raw = got_data
                shm_hit = True
    except Exception:
        shm_hit = False
    if not shm_hit:
        disk_raw: dict | None = None
        try:
            with open(dpath, "r", encoding="utf-8") as fh:
                got = json.load(fh, parse_constant=_reject_json_constant)
            if isinstance(got, dict):
                disk_raw = got
        except (OSError, ValueError, TypeError):
            disk_raw = None
        if isinstance(cached, dict) and _DEMAND_CACHE.get("shm_seq") is not None:
            # SHM 已附着过：瞬时撞写时优先保留缓存，仅当磁盘文件更新时才采用
            if disk_raw is not None and _raw_ts(disk_raw) > _raw_ts(cached):
                raw = disk_raw
            else:
                raw = cached
        else:
            raw = disk_raw if disk_raw is not None else {}
    _DEMAND_CACHE["at"] = now
    _DEMAND_CACHE["raw"] = raw
    try:
        hz = float(raw.get("minimap_hz", default_hz))
    except (TypeError, ValueError):
        hz = float(default_hz)
    _DEMAND_CACHE["hz"] = max(2.0, min(30.0, hz))
    return raw


def read_minimap_hz(default: float = 25.0) -> float:
    """读取脚本写入的小地图帧率需求（Hz）。

    0.2s 缓存；文件缺失/损坏一律回退 default，保证宿主永远不会因为
    需求文件的问题停摆或卡死。
    """
    raw = _read_demand_raw(default)
    if not raw:
        return float(default)
    return float(_DEMAND_CACHE.get("hz") or default)


def read_realme_gate():
    """读取脚本维护的 realme 锚点门控椭圆 [cx,cy,rx,ry]；没有返回 None。"""
    raw = _read_demand_raw()
    gate = raw.get("realme_gate")
    if isinstance(gate, (list, tuple)) and len(gate) == 4:
        try:
            return [float(v) for v in gate]
        except (TypeError, ValueError):
            return None
    return None


def _atomic_write(payload: dict, path: str) -> None:
    """先写独立 .tmp 再 os.replace，保证脚本永远读不到半截 JSON（并禁止 NaN/Infinity）。"""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, allow_nan=False)
            fh.flush()
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _flush_path_locked(path: str) -> None:
    """把某个路径的待写 payload 真正落盘。"""
    payload = _pending.pop(path, None)
    if payload is None:
        return
    try:
        _atomic_write(payload, path)
    except (OSError, TypeError, ValueError):
        pass
    _last_flush_at[path] = time.monotonic()


def _flush_path(path: str) -> None:
    """线程安全地把某个路径的待写 payload 真正落盘。"""
    with _WRITE_LOCK:
        _flush_path_locked(path)


def flush_now(path: str | None = None) -> None:
    """强制把内存缓存落盘。主程序退出 / 脚本停止时必须调用，避免最后一帧丢失。"""
    with _WRITE_LOCK:
        if path is None:
            for p in list(_pending.keys()):
                _flush_path_locked(p)
        else:
            _flush_path_locked(path)


def publish(zone, image_size, markers, seq: int, settings: dict | None = None,
            path: str | None = None, source: str = "screen",
            diag: dict | None = None, locator: dict | None = None) -> dict:
    """由主进程调用；zone 是屏幕绝对 (x,y,w,h)，markers 来自 app.minimap。

    diag 只在黄菱形丢失帧带上（哪个候选、哪条判据没过），供脚本日志取证。

    实现：先更新内存 _pending，再按时间闸决定是否立即落盘。
    这样 12fps 屏幕模式和 60fps 采集卡模式都会被压到 ≤25Hz 真正写盘。
    """
    now_mono = time.monotonic()
    payload = {
        "version": int(seq),
        "updated_at": time.time(),
        "updated_mono": now_mono,
        "seq": int(seq),
        "source": str(source),
        "zone": [int(v) for v in zone] if zone else None,
        "image_size": [int(v) for v in image_size] if image_size else None,
        "markers": list(markers or []),
        "settings": dict(settings or {}),
    }
    if diag:
        payload["diag"] = dict(diag)
    # 全图巡路的影子定位信息（自动框偏差 / 黄点饱和）；其他模式不写这个键，
    # 保证旧读取端拿到的 payload 与改动前完全一致。
    if locator:
        payload["locator"] = dict(locator)

    target = path or state_path()
    with _WRITE_LOCK:
        shm_ok = _shm_ipc.write_channel(target, payload)
        _pending[target] = payload
        if shm_ok and not _JSON_BACKUP_ENABLED:
            return payload

        now = now_mono
        last = _last_flush_at.get(target, 0.0)
        interval = _JSON_BACKUP_INTERVAL_S if shm_ok else _DIRTY_INTERVAL_S
        if now - last >= interval:
            _flush_path_locked(target)

    return payload


# --------------------------------------------------------------------------- #
# 脚本侧读取 API（优先无锁共享内存，不可用时无缝回退到 JSON 文件）
# --------------------------------------------------------------------------- #
class MinimapSnapshot:
    def __init__(self, raw: dict) -> None:
        self.seq = int(raw.get("seq", 0))
        self.ts = float(raw.get("updated_at", 0.0))
        # S3: 单调时钟时间戳（同机跨进程安全，不受 NTP 系统校时跳变影响）
        _mono = raw.get("updated_mono")
        self.mono_ts = float(_mono) if _mono is not None else None
        self.source = str(raw.get("source", "screen"))
        self.zone = tuple(int(v) for v in raw["zone"]) if raw.get("zone") else None
        self.image_size = (tuple(int(v) for v in raw["image_size"])
                           if raw.get("image_size") else None)
        self.markers = [dict(m) for m in (raw.get("markers") or []) if isinstance(m, dict)]
        self.settings = dict(raw.get("settings") or {})
        # 黄菱形丢失帧的诊断（候选面积/填充率/顶点/白心/未通过判据）
        self.diag = dict(raw.get("diag") or {})
        # 全图巡路影子定位（自动框 / 饱和度）；没有该键时为空 dict
        self.locator = dict(raw.get("locator") or {})

    @property
    def age_ms(self) -> float:
        if self.mono_ts is not None:
            delta = time.monotonic() - self.mono_ts
            # 跨系统重启残留的磁盘 JSON 可能出现 updated_mono > 当前 monotonic，
            # 此时回退墙钟时间避免把历史残留文件误判成 0ms 新鲜帧。
            if delta >= -1.0:
                return max(0.0, delta * 1000.0)
        return (time.time() - self.ts) * 1000.0

    @property
    def size(self) -> tuple[int, int] | None:
        """小地图区域宽高（用于把标记坐标归一化）。"""
        if self.zone:
            return int(self.zone[2]), int(self.zone[3])
        return self.image_size

    def _kind(self, kind: str) -> list[dict]:
        return [m for m in self.markers if m.get("kind") == kind]

    @property
    def me(self) -> dict | None:
        items = self._kind("me")
        return max(items, key=lambda m: m.get("conf", 0.0)) if items else None

    @property
    def others(self) -> list[dict]:
        return sorted(self._kind("other"), key=lambda m: m.get("conf", 0.0), reverse=True)

    @property
    def teammates(self) -> list[dict]:
        return sorted(self._kind("teammate"), key=lambda m: m.get("conf", 0.0),
                      reverse=True)

    def as_dict(self) -> dict:
        return {
            "seq": self.seq, "ts": self.ts, "age_ms": self.age_ms,
            "source": self.source, "zone": self.zone, "size": self.size,
            "me": self.me, "others": self.others, "teammates": self.teammates,
            "settings": self.settings, "markers": self.markers,
            "diag": self.diag,
        }


class MinimapAPI:
    """注入到脚本命名空间的 ``minimap`` 对象。"""

    def __init__(self, path: str | None = None) -> None:
        self._path = path
        self._shm_seq: int | None = None
        self._shm_raw: dict | None = None
        self._lock = threading.Lock()

    def snapshot(self) -> MinimapSnapshot | None:
        path = self._path or state_path()
        cached_raw: dict | None = None
        with self._lock:
            got = _shm_ipc.read_channel(path, last_seq=self._shm_seq)
            if got is not None:
                seq, data = got
                if data is _shm_ipc.UNCHANGED and isinstance(self._shm_raw, dict):
                    return MinimapSnapshot(self._shm_raw)
                if isinstance(data, dict):
                    self._shm_seq = seq
                    self._shm_raw = data
                    return MinimapSnapshot(data)
            cached_raw = self._shm_raw
        disk_raw: dict | None = None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh, parse_constant=_reject_json_constant)
            if isinstance(raw, dict):
                disk_raw = raw
        except (OSError, ValueError):
            disk_raw = None
        if isinstance(cached_raw, dict):
            # 曾成功读过 SHM：瞬时撞写时不让更旧的磁盘冷备覆盖热缓存
            if disk_raw is not None and _raw_ts(disk_raw) > _raw_ts(cached_raw):
                return MinimapSnapshot(disk_raw)
            return MinimapSnapshot(cached_raw)
        return MinimapSnapshot(disk_raw) if disk_raw is not None else None

    def latest(self, max_age_ms: float | None = 600) -> MinimapSnapshot | None:
        snap = self.snapshot()
        if snap is None:
            return None
        if max_age_ms is not None and snap.age_ms > max_age_ms:
            return None
        return snap
