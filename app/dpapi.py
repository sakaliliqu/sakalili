"""Windows DPAPI 密码封装：配置仅保存当前用户可解密的密文。"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


_crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_crypt32.CryptProtectData.argtypes = (
    ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(_DATA_BLOB),
    ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB))
_crypt32.CryptProtectData.restype = wintypes.BOOL
_crypt32.CryptUnprotectData.argtypes = (
    ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.POINTER(_DATA_BLOB),
    ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB))
_crypt32.CryptUnprotectData.restype = wintypes.BOOL
_kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
_kernel32.LocalFree.restype = ctypes.c_void_p
CRYPTPROTECT_UI_FORBIDDEN = 0x01


def _blob(data: bytes) -> tuple[_DATA_BLOB, object]:
    buf = ctypes.create_string_buffer(data, max(1, len(data)))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte))), buf


def protect_password(password: str) -> str:
    raw = str(password).encode("utf-8")
    if not raw:
        return ""
    src, src_buf = _blob(raw)
    out = _DATA_BLOB()
    try:
        if not _crypt32.CryptProtectData(
                ctypes.byref(src), "YoloScreenDetector reconnect", None,
                None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out)):
            raise OSError(ctypes.get_last_error(), "CryptProtectData 失败")
        encrypted = ctypes.string_at(out.pbData, out.cbData)
        return "dpapi1:" + base64.b64encode(encrypted).decode("ascii")
    finally:
        ctypes.memset(src_buf, 0, len(raw))
        if out.pbData:
            _kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def unprotect_password(token: str) -> str:
    token = str(token or "").strip()
    if not token:
        return ""
    if not token.startswith("dpapi1:"):
        raise ValueError("重连密码不是 DPAPI 密文")
    try:
        encrypted = base64.b64decode(token[7:], validate=True)
    except Exception as exc:
        raise ValueError("重连密码 DPAPI Base64 无效") from exc
    src, src_buf = _blob(encrypted)
    out = _DATA_BLOB()
    try:
        if not _crypt32.CryptUnprotectData(
                ctypes.byref(src), None, None, None, None,
                CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out)):
            raise OSError(ctypes.get_last_error(), "CryptUnprotectData 失败")
        raw = ctypes.string_at(out.pbData, out.cbData)
        try:
            return raw.decode("utf-8")
        finally:
            ctypes.memset(out.pbData, 0, len(raw))
    finally:
        ctypes.memset(src_buf, 0, len(encrypted))
        if out.pbData:
            _kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))
