"""跨进程无锁共享内存 IPC（Seqlock + CRC32，纯标准库，Windows/Linux 通用）。

用途：
    替代高频 JSON 落盘（minimap_state / live_results / hpmp_state），将宿主 → 脚本的
    高频状态传输从磁盘 I/O（数毫秒 + 200ms 降频）降至纯内存读取（<0.1ms，零磁盘写入）。

协议布局（固定大小 SharedMemory）：
    [0:4]   magic   = b"YSD1"
    [4:8]   seq     = uint32（奇数=正在写入，偶数=稳定可读，0=尚未初始化）
    [8:12]  length  = uint32（UTF-8 JSON 字节长度）
    [12:16] crc32   = uint32（payload 的 CRC32 校验）
    [16:16+length] payload（UTF-8 编码的紧凑 JSON）

特性：
    - 读写完全无锁（Seqlock 双重 seq 校验 + CRC32），读端永远不会拿到撕裂数据。
    - 读端支持传入 last_seq：帧号未变时 O(1) 返回 UNCHANGED，零拷贝、零 JSON 解析。
    - 任意异常（SHM 不可用、负载超限、句柄失效）静默降级返回 False/None，由调用方无缝回退到 JSON 文件。
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import struct
import threading
import time
import zlib

try:
    from multiprocessing import shared_memory as _shm_mod
except Exception:  # pragma: no cover
    _shm_mod = None

_MAGIC = b"YSD1"
_HEADER_FMT = "<4sIII"
_HEADER_SIZE = struct.calcsize(_HEADER_FMT)
DEFAULT_SHM_SIZE = 256 * 1024  # 256 KB，足够容纳全量 YOLO 检测结果与小地图拓扑定位

UNCHANGED = object()

_REGISTRY_LOCK = threading.Lock()
_WRITERS: dict[str, "ShmChannelWriter"] = {}
_READERS: dict[str, "ShmChannelReader"] = {}


def shm_available() -> bool:
    return _shm_mod is not None


def shm_name_for_path(path: str) -> str:
    """根据文件路径生成稳定、跨平台合法的共享内存名称（24 字符 ASCII）。"""
    norm = os.path.normcase(os.path.abspath(str(path)))
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]
    return f"ysd_ipc_{digest}"


def _unregister_posix_tracker(shm) -> None:
    """POSIX 读端只读挂载不应由 resource_tracker 在退出时 unlink 写端的共享内存。"""
    if os.name == "nt":
        return
    try:
        from multiprocessing import resource_tracker
        name = getattr(shm, "_name", None)
        if name:
            resource_tracker.unregister(name, "shared_memory")
    except Exception:
        pass


class ShmChannelWriter:
    """单写端共享内存通道（进程内线程安全）。"""

    def __init__(self, name: str, size: int = DEFAULT_SHM_SIZE) -> None:
        self.name = str(name)
        self.size = max(4096, int(size))
        self._lock = threading.Lock()
        self._shm = None
        self._seq = 0
        self._disabled = not shm_available()
        self._last_open_fail_at = 0.0

    def _ensure_open(self) -> bool:
        if self._disabled:
            return False
        if self._shm is not None:
            return True
        now = time.monotonic()
        if self._last_open_fail_at > 0.0 and (now - self._last_open_fail_at) < 0.5:
            return False
        try:
            self._shm = _shm_mod.SharedMemory(
                name=self.name, create=True, size=self.size)
            # 清空头部，避免读端误读旧残留
            self._shm.buf[:_HEADER_SIZE] = b"\x00" * _HEADER_SIZE
            self._last_open_fail_at = 0.0
            return True
        except FileExistsError:
            try:
                existing = _shm_mod.SharedMemory(name=self.name, create=False)
                if existing.size >= self.size:
                    self._shm = existing
                    # 承接已有偶数 seq，避免读端 last_seq 撞号
                    try:
                        _, prev_seq, _, _ = struct.unpack_from(
                            _HEADER_FMT, self._shm.buf, 0)
                        self._seq = (prev_seq + 2) & 0xFFFFFFFE
                    except Exception:
                        self._seq = 0
                    self._last_open_fail_at = 0.0
                    return True
                existing.close()
                try:
                    existing.unlink()
                except Exception:
                    pass
                self._shm = _shm_mod.SharedMemory(
                    name=self.name, create=True, size=self.size)
                self._shm.buf[:_HEADER_SIZE] = b"\x00" * _HEADER_SIZE
                self._last_open_fail_at = 0.0
                return True
            except OSError:
                # 跨进程并发创建/unlink 竞态可能是瞬时的，限频重试而非永久禁用
                self._last_open_fail_at = now
                return False
            except Exception:
                self._disabled = True
                return False
        except OSError:
            self._last_open_fail_at = now
            return False
        except Exception:
            self._disabled = True
            return False

    def _invalidate_locked(self) -> None:
        """写入失败/负载超限时把 seq 置 0，通知读端立即回退到 JSON 文件，避免锁死在旧 seq。"""
        if self._shm is not None:
            try:
                struct.pack_into("<I", self._shm.buf, 4, 0)
            except Exception:
                pass

    def write_json(self, payload: dict) -> bool:
        """把 dict 编码为 UTF-8 JSON 并用 Seqlock 写入共享内存。"""
        if self._disabled:
            return False
        try:
            raw = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError):
            with self._lock:
                self._invalidate_locked()
            return False
        n = len(raw)
        if n == 0 or _HEADER_SIZE + n > self.size:
            with self._lock:
                self._invalidate_locked()
            return False
        crc = zlib.crc32(raw) & 0xFFFFFFFF

        with self._lock:
            if not self._ensure_open():
                return False
            buf = self._shm.buf
            try:
                # 1) seq 置为奇数：通知读端正在写入
                odd_seq = (self._seq + 1) & 0xFFFFFFFF
                if (odd_seq & 1) == 0:
                    odd_seq = (odd_seq + 1) & 0xFFFFFFFF
                struct.pack_into("<I", buf, 4, odd_seq)
                # 2) 写入负载与元信息
                buf[_HEADER_SIZE:_HEADER_SIZE + n] = raw
                struct.pack_into("<4s", buf, 0, _MAGIC)
                struct.pack_into("<II", buf, 8, n, crc)
                # 3) seq 置为偶数：提交完成，读端可安全读取
                even_seq = (odd_seq + 1) & 0xFFFFFFFF
                if even_seq == 0:
                    even_seq = 2
                struct.pack_into("<I", buf, 4, even_seq)
                self._seq = even_seq
                return True
            except Exception:
                self._invalidate_locked()
                return False

    def close(self, unlink: bool = True) -> None:
        with self._lock:
            # Windows 下读端持句柄时 unlink 无效，先将 seq 置 0 通知读端失效再关闭
            self._invalidate_locked()
            shm = self._shm
            self._shm = None
        if shm is not None:
            try:
                shm.close()
            except Exception:
                pass
            if unlink:
                try:
                    shm.unlink()
                except Exception:
                    pass


class ShmChannelReader:
    """无锁只读共享内存通道；写端未创建时自动限频重连。"""

    def __init__(self, name: str, retry_interval_s: float = 0.5) -> None:
        self.name = str(name)
        self._retry_interval_s = max(0.05, float(retry_interval_s))
        self._lock = threading.Lock()
        self._shm = None
        self._last_try_at = 0.0
        self._disabled = not shm_available()

    def _ensure_open(self) -> bool:
        if self._disabled:
            return False
        if self._shm is not None:
            return True
        now = time.monotonic()
        if now - self._last_try_at < self._retry_interval_s:
            return False
        self._last_try_at = now
        try:
            shm = _shm_mod.SharedMemory(name=self.name, create=False)
            if self.name not in _WRITERS:
                _unregister_posix_tracker(shm)
            self._shm = shm
            return True
        except FileNotFoundError:
            return False
        except Exception:
            return False

    def read_json(self, last_seq: int | None = None):
        """读取最新 JSON dict。

        返回值：
            - ``(seq, dict)``：读到完整且通过 CRC32 的新快照
            - ``(seq, UNCHANGED)``：seq 与 ``last_seq`` 相同（零拷贝短路）
            - ``None``：共享内存尚未就绪或本次读取撞写，调用方可沿用旧快照或回退 JSON 文件
        """
        with self._lock:
            if not self._ensure_open():
                return None
            shm = self._shm
            if shm is None:
                return None
            buf = shm.buf
            cap = shm.size
            for attempt in range(10):
                try:
                    magic, seq1, length, crc = struct.unpack_from(
                        _HEADER_FMT, buf, 0)
                    if magic != _MAGIC or seq1 == 0 or length == 0 or _HEADER_SIZE + length > cap:
                        # seq==0 或魔数无效说明写端已失效/尚未就绪，不必空等
                        if magic == _MAGIC and (seq1 & 1) == 1:
                            if attempt >= 2:
                                time.sleep(0.0005)
                            continue
                        return None
                    if (seq1 & 1) == 1:
                        if attempt >= 2:
                            time.sleep(0.0005)
                        continue
                    if last_seq is not None and seq1 == last_seq:
                        return seq1, UNCHANGED
                    raw = bytes(buf[_HEADER_SIZE:_HEADER_SIZE + length])
                    (seq2,) = struct.unpack_from("<I", buf, 4)
                    if seq2 != seq1:
                        if attempt >= 2:
                            time.sleep(0.0005)
                        continue
                    if (zlib.crc32(raw) & 0xFFFFFFFF) != crc:
                        if attempt >= 2:
                            time.sleep(0.0005)
                        continue
                    data = json.loads(
                        raw.decode("utf-8"),
                        parse_constant=lambda c: (_ for _ in ()).throw(
                            ValueError(f"非法浮点常量: {c}")),
                    )
                    if isinstance(data, dict):
                        return seq1, data
                    return None
                except (ValueError, UnicodeDecodeError):
                    if attempt >= 2:
                        time.sleep(0.0005)
                    continue
                except Exception:
                    self._close_locked()
                    return None
        return None

    def _close_locked(self) -> None:
        shm = self._shm
        self._shm = None
        if shm is not None:
            try:
                shm.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()


def get_writer(path: str, size: int = DEFAULT_SHM_SIZE) -> ShmChannelWriter:
    name = shm_name_for_path(path)
    with _REGISTRY_LOCK:
        w = _WRITERS.get(name)
        if w is None:
            w = ShmChannelWriter(name, size=size)
            _WRITERS[name] = w
        return w


def get_reader(path: str, retry_interval_s: float = 0.5) -> ShmChannelReader:
    name = shm_name_for_path(path)
    with _REGISTRY_LOCK:
        r = _READERS.get(name)
        if r is None:
            r = ShmChannelReader(name, retry_interval_s=retry_interval_s)
            _READERS[name] = r
        return r


def write_channel(path: str, payload: dict, size: int = DEFAULT_SHM_SIZE) -> bool:
    return get_writer(path, size=size).write_json(payload)


def read_channel(path: str, last_seq: int | None = None):
    return get_reader(path).read_json(last_seq=last_seq)


def close_all(unlink_writers: bool = True) -> None:
    with _REGISTRY_LOCK:
        writers = list(_WRITERS.values())
        readers = list(_READERS.values())
        _WRITERS.clear()
        _READERS.clear()
    for r in readers:
        r.close()
    for w in writers:
        w.close(unlink=unlink_writers)


atexit.register(close_all, True)
