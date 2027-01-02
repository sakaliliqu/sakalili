"""LKVM v1 共享内存读写（Windows，Local 会话命名空间）。

协议：64 字节小端头 ``<4sIIIIIIIQQI12x``，magic ``b"LKVM"``、version 1；
64 字节头后紧跟两个等长活动槽，写入端先写非活动槽 payload，再一次性刷新头。
读取端双读头做一致性校验，按 fmt_code 转 BGR。
"""

from __future__ import annotations

import ctypes
import os
import re
import struct
import threading
import time
from ctypes import wintypes

import numpy as np

try:  # OpenCV 只用于 YUV → BGR；纯 BGR/RGB 不依赖
    import cv2
except Exception:  # pragma: no cover
    cv2 = None

HEADER_STRUCT = struct.Struct("<4sIIIIIIIQQI12x")
HEADER_SIZE = 64
MAGIC = b"LKVM"
VERSION = 1
MIN_SLOT = 6144
MAX_SLOT = 64 * 1024 * 1024
MAX_DATA = 35389440

FMT_YUY2, FMT_BGR, FMT_NV12, FMT_BGRA, FMT_RGB, FMT_RGBA = 0, 1, 2, 3, 4, 5
FMT_UYVY, FMT_I420, FMT_NV21, FMT_YV12, FMT_YVYU = 6, 7, 8, 9, 10
FMT_NAMES = {
    0: "YUY2", 1: "BGR", 2: "NV12", 3: "BGRA", 4: "RGB", 5: "RGBA",
    6: "UYVY", 7: "I420", 8: "NV21", 9: "YV12", 10: "YVYU",
}
NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")


class LkvmError(RuntimeError):
    """协议/尺寸/格式不匹配等可读错误。"""


class LkvmStalled(LkvmError):
    """写入端退出或 seq 停滞。"""


def normalize_name(name: str) -> str:
    text = str(name or "").strip()
    if text.lower().startswith("global\\"):
        raise LkvmError("共享内存名称不要加 Global\\ 前缀（只允许当前桌面会话）")
    if not NAME_RE.match(text):
        raise LkvmError("共享内存名称只能是 1–128 位字母/数字/._-")
    return text


def expected_len(fmt_code: int, width: int, height: int) -> int:
    if fmt_code in (FMT_BGR, FMT_RGB):
        return width * height * 3
    if fmt_code in (FMT_BGRA, FMT_RGBA):
        return width * height * 4
    if fmt_code in (0, 6, 10):
        return width * height * 2
    if fmt_code in (2, 7, 8, 9):
        return width * height * 3 // 2
    raise LkvmError(f"未知像素格式编码 {fmt_code}")


def _check_geometry(fmt_code: int, width: int, height: int) -> None:
    if not (64 <= width <= 4096 and 64 <= height <= 2160):
        raise LkvmError(f"帧尺寸 {width}x{height} 超出协议范围 64..4096 x 64..2160")
    if fmt_code in (0, 6, 10) and width % 2 != 0:
        raise LkvmError(f"{FMT_NAMES[fmt_code]} 要求宽度为偶数，当前 {width}")
    if fmt_code in (2, 7, 8, 9) and (width % 2 or height % 2):
        raise LkvmError(f"{FMT_NAMES[fmt_code]} 要求宽高均为偶数，当前 {width}x{height}")


def to_bgr(raw, width: int, height: int, fmt_code: int) -> np.ndarray:
    _check_geometry(fmt_code, width, height)
    arr = raw if isinstance(raw, np.ndarray) else np.frombuffer(raw, dtype=np.uint8)
    need = expected_len(fmt_code, width, height)
    if arr.size != need:
        raise LkvmError(f"帧数据长度 {arr.size} 与理论长度 {need} 不匹配")
    if fmt_code == FMT_BGR:
        # 直接返回只读视图，省掉一次整帧 copy；调用方只读（如 cvtColor）即可
        return arr.reshape(height, width, 3)
    if fmt_code == FMT_RGB:
        view = arr.reshape(height, width, 3)
        # 整帧翻转优先走 cv2.cvtColor（比 numpy 负步长切片快 4~5 倍）
        if cv2 is not None:
            return cv2.cvtColor(view, cv2.COLOR_RGB2BGR)
        return np.ascontiguousarray(view[:, :, ::-1])
    if fmt_code == FMT_BGRA:
        view = arr.reshape(height, width, 4)
        if cv2 is not None:
            return cv2.cvtColor(view, cv2.COLOR_BGRA2BGR)
        return np.ascontiguousarray(view[:, :, :3])
    if fmt_code == FMT_RGBA:
        view = arr.reshape(height, width, 4)
        if cv2 is not None:
            return cv2.cvtColor(view, cv2.COLOR_RGBA2BGR)
        return np.ascontiguousarray(view[:, :, [2, 1, 0]])
    if cv2 is None:
        raise LkvmError(f"缺少 OpenCV，无法把 {FMT_NAMES.get(fmt_code)} 转为 BGR")
    code = {
        0: cv2.COLOR_YUV2BGR_YUY2,
        6: cv2.COLOR_YUV2BGR_UYVY,
        10: cv2.COLOR_YUV2BGR_YVYU,
        2: cv2.COLOR_YUV2BGR_NV12,
        7: cv2.COLOR_YUV2BGR_I420,
        8: cv2.COLOR_YUV2BGR_NV21,
        9: cv2.COLOR_YUV2BGR_YV12,
    }.get(fmt_code)
    if code is None:
        raise LkvmError(f"不支持的像素格式 {fmt_code}")
    if fmt_code in (2, 7, 8, 9):
        shape = (height * 3 // 2, width)
    else:
        shape = (height, width, 2)
    return cv2.cvtColor(arr.reshape(shape), code)


# --------------------------------------------------------------------------- #
# Win32 shared memory
# --------------------------------------------------------------------------- #
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateFileMappingW.argtypes = (
    wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
    wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
)
_k32.CreateFileMappingW.restype = wintypes.HANDLE
_k32.OpenFileMappingW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
_k32.OpenFileMappingW.restype = wintypes.HANDLE
_k32.MapViewOfFile.restype = ctypes.c_void_p
_k32.MapViewOfFile.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                               wintypes.DWORD, ctypes.c_size_t)
_k32.UnmapViewOfFile.argtypes = (ctypes.c_void_p,)
_k32.UnmapViewOfFile.restype = wintypes.BOOL
_k32.CloseHandle.argtypes = (wintypes.HANDLE,)
_k32.CloseHandle.restype = wintypes.BOOL
_k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
_k32.GetExitCodeProcess.restype = wintypes.BOOL


class _MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p),
                ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wintypes.DWORD),
                ("__alignment1", wintypes.DWORD),
                ("RegionSize", ctypes.c_size_t),
                ("State", wintypes.DWORD),
                ("Protect", wintypes.DWORD),
                ("Type", wintypes.DWORD),
                ("__alignment2", wintypes.DWORD)]


_k32.VirtualQuery.argtypes = (ctypes.c_void_p,
                              ctypes.POINTER(_MEMORY_BASIC_INFORMATION),
                              ctypes.c_size_t)
_k32.VirtualQuery.restype = ctypes.c_size_t

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
PAGE_READWRITE = 0x04
FILE_MAP_WRITE = 0x0002
FILE_MAP_READ = 0x0004
ERROR_ALREADY_EXISTS = 183
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _winerr(prefix: str) -> LkvmError:
    err = ctypes.get_last_error()
    return LkvmError(f"{prefix}（WinError={err}）")


def pid_alive(pid: int) -> bool:
    if not pid:
        return False
    h = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        if not _k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        _k32.CloseHandle(h)


def _create_mapping(name: str, size: int):
    hi, lo = (size >> 32) & 0xFFFFFFFF, size & 0xFFFFFFFF
    ctypes.set_last_error(0)
    h = _k32.CreateFileMappingW(wintypes.HANDLE(INVALID_HANDLE_VALUE), None,
                                 PAGE_READWRITE, hi, lo, name)
    if not h:
        raise _winerr(f"创建共享内存 {name!r} 失败")
    return h


def _open_mapping(name: str):
    h = _k32.OpenFileMappingW(FILE_MAP_READ, False, name)
    if not h:
        raise _winerr(f"打开共享内存 {name!r} 失败（写入端未启动或名称不对；"
                      f"如需采集卡画面，请先在「发布LKVM」页启动或单独运行 "
                      f"lkvm_publisher.py，共享内存名称需一致）")
    return h


class LkvmShmWriter:
    """把 BGR 帧写入 LKVM v1 共享内存（双缓冲，无锁）。"""

    def __init__(self, name: str = "LocalKVM_Frame_v1",
                 max_width: int = 1920, max_height: int = 1080) -> None:
        self._h = None
        self._view = None
        self.name = normalize_name(name)
        # 同名已有活跃写入端时拒绝，避免两个进程互相覆盖
        existing = None
        try:
            probe = LkvmShmReader(self.name)
            try:
                existing = probe.probe()
            finally:
                probe.close()
        except LkvmError:
            existing = None
        if existing and existing.get("alive"):
            raise LkvmError(f"共享内存 {self.name!r} 已有活跃写入端"
                            f"（pid={existing['writer_pid']}）")
        raw = int(max_width) * int(max_height) * 3
        self.slot_size = max(MIN_SLOT, ((raw + 4095) // 4096) * 4096)
        if self.slot_size > MAX_SLOT:
            raise LkvmError(f"slot_size={self.slot_size} 超过 64 MiB 上限")
        self.total_size = HEADER_SIZE + 2 * self.slot_size
        self.pid = os.getpid()
        self.seq = 0
        self.active_slot = 1
        self._h = _create_mapping(self.name, self.total_size)
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            # 段已存在（可能是上次退出留下的）：尺寸与实际区域容量都必须足够，否则拒绝覆盖
            ok_size = False
            try:
                old = LkvmShmReader(self.name)
                try:
                    ok_size = (
                        old._region_size >= self.total_size
                        and old._parse(old._raw(0, HEADER_SIZE))["slot_size"] == self.slot_size
                    )
                finally:
                    old.close()
            except LkvmError:
                ok_size = False
            if not ok_size:
                _k32.CloseHandle(self._h)
                self._h = None
                raise LkvmError(f"同名共享内存 {self.name!r} 已存在且尺寸/协议不匹配，"
                                f"请换一个名称")
        view = _k32.MapViewOfFile(self._h, FILE_MAP_WRITE, 0, 0, 0)
        if not view:
            err = _winerr("映射共享内存失败")
            _k32.CloseHandle(self._h)
            self._h = None
            raise err
        self._view = view
        self._buf = (ctypes.c_ubyte * self.total_size).from_address(view)
        self._write_header(0, 0, 0, FMT_BGR, 0, 0, 0, self.pid)

    def _write_header(self, slot, w, h, fmt_code, data_len, seq, ts_ns, pid) -> None:
        raw = HEADER_STRUCT.pack(MAGIC, VERSION, self.slot_size, int(slot),
                                 int(w), int(h), int(fmt_code), int(data_len),
                                 int(seq), int(ts_ns), int(pid))
        ctypes.memmove(self._view, raw, HEADER_SIZE)

    def publish_bgr(self, frame: np.ndarray) -> int:
        if frame is None or frame.ndim != 3 or frame.shape[2] != 3:
            raise LkvmError(f"需要 (H,W,3) BGR，当前 {getattr(frame, 'shape', None)}")
        if frame.dtype != np.uint8 or not frame.flags["C_CONTIGUOUS"]:
            frame = np.ascontiguousarray(frame, dtype=np.uint8)
        h, w = frame.shape[:2]
        _check_geometry(FMT_BGR, w, h)
        data_len = w * h * 3
        if data_len > self.slot_size:
            raise LkvmError(f"帧 {w}x{h} 需要 {data_len} 字节，超过槽容量 {self.slot_size}")
        nxt = 0 if self.seq == 0 else (1 - self.active_slot)
        offset = HEADER_SIZE + nxt * self.slot_size
        ctypes.memmove(self._view + offset, frame.ctypes.data, data_len)
        self.seq += 1
        self.active_slot = nxt
        self._write_header(nxt, w, h, FMT_BGR, data_len, self.seq,
                           time.perf_counter_ns(), self.pid)
        return self.seq

    def close(self) -> None:
        if getattr(self, "_view", None):
            try:
                self._write_header(self.active_slot, 0, 0, FMT_BGR, 0,
                                   self.seq, time.perf_counter_ns(), 0)
            except Exception:
                pass
            _k32.UnmapViewOfFile(self._view)
            self._view = None
        if getattr(self, "_h", None):
            _k32.CloseHandle(self._h)
            self._h = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


class LkvmShmReader:
    """读取 LKVM v1 共享内存，双读校验后按格式转 BGR。"""

    def __init__(self, name: str) -> None:
        self._h = None
        self._view = None
        self.name = normalize_name(name)
        # 读/关互斥：close() 会等正在进行的 memcpy 读完再卸载，避免访问已卸载内存
        self._lock = threading.RLock()
        self._h = _open_mapping(self.name)
        view = _k32.MapViewOfFile(self._h, FILE_MAP_READ, 0, 0, 0)
        if not view:
            err = _winerr("映射共享内存失败")
            _k32.CloseHandle(self._h)
            self._h = None
            raise err
        # 防止把非 LKVM 的小 Section 当成 64 字节头读取（扫描时会遇到很多这种段）
        mbi = _MEMORY_BASIC_INFORMATION()
        if not _k32.VirtualQuery(view, ctypes.byref(mbi), ctypes.sizeof(mbi)) \
                or mbi.RegionSize < HEADER_SIZE:
            _k32.UnmapViewOfFile(view)
            _k32.CloseHandle(self._h)
            self._h = None
            raise LkvmError(f"共享内存 {self.name!r} 小于 64 字节，不是 LKVM v1")
        self._view = view
        self._region_size = int(mbi.RegionSize)
        self.info = {}

    def _raw(self, offset: int, size: int) -> bytes:
        with self._lock:
            if not getattr(self, "_view", None):
                raise LkvmError("共享内存读取端已关闭")
            if offset < 0 or size < 0 or offset + size > self._region_size:
                raise LkvmError(
                    f"共享内存越界读取：offset={offset} size={size} region={self._region_size}")
            return ctypes.string_at(self._view + offset, size)

    @staticmethod
    def _parse(raw: bytes, check_alive: bool = False) -> dict:
        (magic, version, slot_size, active, w, h, fmt_code, data_len,
         seq, ts_ns, pid) = HEADER_STRUCT.unpack(raw)
        if magic != MAGIC:
            raise LkvmError("不是 LKVM v1 共享内存（magic 不符）")
        if version != VERSION:
            raise LkvmError(f"LKVM 版本 {version} 不受支持（只支持 1）")
        if not (MIN_SLOT <= slot_size <= MAX_SLOT):
            raise LkvmError(f"slot_size={slot_size} 超出 6144..64MiB")
        if active not in (0, 1):
            raise LkvmError(f"active_slot={active} 非法")
        if pid == 0:
            # 写入端已退出：不再校验几何，交给调用方报“写入端已退出”
            return {"magic": magic, "version": version, "slot_size": slot_size,
                    "active_slot": active, "width": w, "height": h,
                    "fmt_code": fmt_code, "fmt": FMT_NAMES.get(fmt_code, str(fmt_code)),
                    "data_len": data_len, "seq": seq, "ts_ns": ts_ns,
                    "writer_pid": pid, "alive": False}
        if seq > 0:
            _check_geometry(fmt_code, w, h)
            need = expected_len(fmt_code, w, h)
            if data_len != need:
                raise LkvmError(
                    f"帧数据长度 {data_len} 与理论长度 {need} 不匹配"
                    f"（{FMT_NAMES.get(fmt_code, fmt_code)} {w}x{h}）")
            if data_len > slot_size or data_len > MAX_DATA:
                raise LkvmError(f"data_len={data_len} 超过协议上限")
        # 热路径（read_bgr 轮询）不需要进程存活查询：每次 OpenProcess 都是系统调用，
        # 60fps 轮询时每秒上千次；只在 probe/扫描/写入端互斥检查时按需查。
        return {"magic": magic, "version": version, "slot_size": slot_size,
                "active_slot": active, "width": w, "height": h,
                "fmt_code": fmt_code, "fmt": FMT_NAMES.get(fmt_code, str(fmt_code)),
                "data_len": data_len, "seq": seq, "ts_ns": ts_ns,
                "writer_pid": pid,
                "alive": pid_alive(pid) if check_alive else None}

    def probe(self) -> dict:
        h1 = self._parse(self._raw(0, HEADER_SIZE), check_alive=True)
        if h1["writer_pid"] == 0:
            raise LkvmStalled("写入端已退出（writer_pid=0）")
        if h1["seq"] == 0:
            raise LkvmError("尚未写入有效画面帧（seq=0）")
        self.info = h1
        return h1

    def _view_array(self, offset: int, size: int) -> np.ndarray:
        """映射内存的只读 numpy 视图（仅应在持 self._lock 期间临时访问并立即拷贝/转色）。"""
        with self._lock:
            if not getattr(self, "_view", None):
                raise LkvmError("共享内存读取端已关闭")
            if offset < 0 or size < 0 or offset + size > self._region_size:
                raise LkvmError(
                    f"共享内存越界映射：offset={offset} size={size} region={self._region_size}")
            view = self._view
        buf = (ctypes.c_ubyte * size).from_address(view + offset)
        return np.frombuffer(buf, dtype=np.uint8)

    def read_bgr(self, wait_new: bool = False, timeout: float = 0.5,
                 last_seq: int = 0, copy_payload: bool = True):
        """读一帧独立 BGR 副本（前置双读 + 持锁拷贝/转色 + 后置 seq 校验，杜绝撕裂与释放后读）。"""
        deadline = time.monotonic() + float(timeout)
        stall_seq = None
        stall_since = 0.0
        while True:
            raw1 = self._raw(0, HEADER_SIZE)
            try:
                h1 = self._parse(raw1)
            except LkvmError:
                # 写端（OBS 插件）重建/刷新映射的瞬间，头部可能还是全 0 或半写
                # （magic 不符）：属协议瞬态，本次 timeout 内继续等头部恢复，
                # 整个 timeout 都没恢复才抛给上层走自动重连（2026-12-20）。
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.005)
                continue
            if h1["writer_pid"] == 0:
                raise LkvmStalled("写入端已退出（writer_pid=0）")
            if h1["seq"] == 0:
                if time.monotonic() >= deadline:
                    raise LkvmError("尚未写入有效画面帧（seq=0）")
                time.sleep(0.005)
                continue
            raw2 = self._raw(0, HEADER_SIZE)
            try:
                h2 = self._parse(raw2)
            except LkvmError:
                h2 = None
            same = raw2[:52] == raw1[:52]
            advanced = (h2 is not None and h2["seq"] == h1["seq"] + 1
                        and h2["active_slot"] != h1["active_slot"]
                        and h2["width"] == h1["width"]
                        and h2["height"] == h1["height"]
                        and h2["fmt_code"] == h1["fmt_code"]
                        and h2["writer_pid"] == h1["writer_pid"])
            if same or advanced:
                use = h1 if same else h2
                use_raw = raw1 if same else raw2
                if use["seq"] != last_seq or not wait_new:
                    total_need = HEADER_SIZE + 2 * use["slot_size"]
                    offset = HEADER_SIZE + use["active_slot"] * use["slot_size"]
                    if total_need > self._region_size or offset + use["data_len"] > self._region_size:
                        raise LkvmError(
                            f"共享内存容量不足：{self._region_size} < {max(total_need, offset + use['data_len'])}")
                    with self._lock:
                        if not getattr(self, "_view", None):
                            raise LkvmError("共享内存读取端已关闭")
                        if copy_payload or use["fmt_code"] == FMT_BGR:
                            payload = ctypes.string_at(self._view + offset, use["data_len"])
                        else:
                            buf = (ctypes.c_ubyte * use["data_len"]).from_address(self._view + offset)
                            payload = np.frombuffer(buf, dtype=np.uint8)
                        bgr = to_bgr(payload, use["width"], use["height"], use["fmt_code"])
                        if not isinstance(payload, bytes) and use["fmt_code"] == FMT_BGR:
                            bgr = bgr.copy()
                        raw3 = ctypes.string_at(self._view, HEADER_SIZE)
                    # 后置 seq 校验：若拷贝期间写端已切换/覆写该槽，丢弃疑似撕裂帧重试
                    if raw3[:52] != use_raw[:52]:
                        if time.monotonic() >= deadline:
                            return None
                        continue
                    self.info = use
                    return use["seq"], use["ts_ns"], use["fmt_code"], bgr
            if stall_seq != h1["seq"]:
                stall_seq, stall_since = h1["seq"], time.monotonic()
            elif time.monotonic() - stall_since > 2.0:
                raise LkvmStalled(f"seq 停滞超过 2 秒（seq={h1['seq']}, pid={h1['writer_pid']}）")
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.005)

    def close(self) -> None:
        with self._lock:
            if getattr(self, "_view", None):
                _k32.UnmapViewOfFile(self._view)
                self._view = None
            if getattr(self, "_h", None):
                _k32.CloseHandle(self._h)
                self._h = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 自动扫描：枚举当前会话 BaseNamedObjects 下的 Section，探 64 字节头
# --------------------------------------------------------------------------- #
_ntdll = ctypes.WinDLL("ntdll")


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [("Length", ctypes.c_ushort), ("MaximumLength", ctypes.c_ushort),
                ("Buffer", ctypes.c_void_p)]


class _OBJECT_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Length", ctypes.c_ulong), ("RootDirectory", wintypes.HANDLE),
                ("ObjectName", ctypes.POINTER(_UNICODE_STRING)),
                ("Attributes", ctypes.c_ulong),
                ("SecurityDescriptor", ctypes.c_void_p),
                ("SecurityQualityOfService", ctypes.c_void_p)]


class _OBJECT_DIRECTORY_INFORMATION(ctypes.Structure):
    _fields_ = [("Name", _UNICODE_STRING), ("TypeName", _UNICODE_STRING)]


_ntdll.NtOpenDirectoryObject.argtypes = (
    ctypes.POINTER(wintypes.HANDLE), wintypes.ULONG,
    ctypes.POINTER(_OBJECT_ATTRIBUTES))
_ntdll.NtOpenDirectoryObject.restype = ctypes.c_long
_ntdll.NtQueryDirectoryObject.argtypes = (
    wintypes.HANDLE, ctypes.c_void_p, wintypes.ULONG, wintypes.BOOLEAN,
    wintypes.BOOLEAN, ctypes.POINTER(wintypes.ULONG),
    ctypes.POINTER(wintypes.ULONG))
_ntdll.NtQueryDirectoryObject.restype = ctypes.c_long


def _ustr(handle) -> str:
    if not handle.Length or not handle.Buffer:
        return ""
    return ctypes.wstring_at(handle.Buffer, handle.Length // 2)


def _session_dir() -> str:
    sid = wintypes.DWORD()
    if not _k32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
        raise _winerr("取当前会话 ID 失败")
    return rf"\Sessions\{sid.value}\BaseNamedObjects"


def _list_sections() -> list[str]:
    path = _session_dir()
    buf = ctypes.create_unicode_buffer(path)
    us = _UNICODE_STRING(len(path) * 2, (len(path) + 1) * 2,
                         ctypes.cast(buf, ctypes.c_void_p))
    attr = _OBJECT_ATTRIBUTES(ctypes.sizeof(_OBJECT_ATTRIBUTES), None,
                              ctypes.pointer(us), 0x40, None, None)
    handle = wintypes.HANDLE()
    status = _ntdll.NtOpenDirectoryObject(ctypes.byref(handle), 3, ctypes.byref(attr))
    if status != 0:
        raise LkvmError(f"打开会话命名空间失败（NTSTATUS=0x{status & 0xFFFFFFFF:08x}）")
    names: list[str] = []
    size = 65536
    raw = (ctypes.c_ubyte * size)()
    ctx = ctypes.c_ulong(0)
    ret = ctypes.c_ulong(0)
    ent_size = ctypes.sizeof(_OBJECT_DIRECTORY_INFORMATION)
    first = True
    try:
        while True:
            status = _ntdll.NtQueryDirectoryObject(
                handle, raw, size, False, first, ctypes.byref(ctx), ctypes.byref(ret))
            first = False
            status_u = status & 0xFFFFFFFF
            if status_u == 0x8000001A:  # STATUS_NO_MORE_ENTRIES
                break
            if status_u not in (0, 0x105):  # 0 / STATUS_MORE_ENTRIES
                break
            off = 0
            while off + ent_size <= ret.value:
                info = _OBJECT_DIRECTORY_INFORMATION.from_buffer(raw, off)
                name = _ustr(info.Name)
                typ = _ustr(info.TypeName)
                if not name:
                    break
                if typ.lower() == "section" and NAME_RE.match(name):
                    names.append(name)
                off += ent_size
            if status_u == 0:
                break
    finally:
        _k32.CloseHandle(handle)
    return names


def discover_shm_streams(verify_active: bool = True) -> list[dict]:
    """扫描当前会话里的 LKVM v1 流；verify_active 时只返回 writer 存活且 seq>0 的。"""
    found: list[dict] = []
    seen = set()
    for name in _list_sections():
        if name in seen:
            continue
        seen.add(name)
        try:
            rd = LkvmShmReader(name)
        except LkvmError:
            continue
        try:
            h1 = rd._parse(rd._raw(0, HEADER_SIZE), check_alive=True)
            if verify_active and (h1["writer_pid"] == 0 or h1["seq"] == 0
                                  or not h1["alive"]):
                continue
            info = dict(h1, name=name)
            found.append(info)
        except LkvmError:
            continue
        finally:
            rd.close()
    return found
