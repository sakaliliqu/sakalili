"""脚本可调用的告警通道：微信桌面端界面模拟 + 企业微信群机器人 webhook。

为什么是"界面模拟"
------------------
微信桌面端没有开放个人号发消息的官方 API，只能模拟键盘/剪贴板操作：
唤醒窗口 → Ctrl+F 搜索联系人 → 粘贴联系人名 → 回车进入会话 → 粘贴内容 → 回车发送。
因此它对微信版本、窗口状态、输入法很敏感，属于"能用但不保证"的通道。

更稳的备选：企业微信群机器人 webhook（官方接口，纯 HTTP，不受界面影响）。
配置方式（任一）：send(..., webhook="https://qyapi.weixin.qq.com/...") 传参，
或设置环境变量 YSD_WECHAT_WEBHOOK，或把地址写进 wechat_webhook.txt 第一行。
配置文件按「exe 同目录（源码运行时是 outputs/）→ _internal → 打包布局上层的
outputs/」依次查找，找不到时会打出尝试过的路径，不再静默跳过。
配置了就走 webhook，没配置才走界面模拟。

已知限制：
  * 只支持发送文本；图片/文件需要写剪贴板 CF_HDROP，当前未实现（会明确报错）；
  * 无法校验"消息真的送达"：微信界面不返回任何可读状态，找不到联系人时消息不会发出，
    但本模块无法区分"发出去了"和"停在搜索页"，这一点在返回值和文档里都写明；
  * 微信窗口被其它置顶窗口遮挡、或本程序没有前台权限时，SendInput 会打到别的窗口，
    所以每一步都检查微信是否在前台，失败立即抛 NotifyError。

加固（防"微信卡死"）
--------------------
界面模拟最容易把微信搞卡的路径是：回车没进会话、搜索框还开着，下一个 Ctrl+V 把整段告警
正文粘进搜索框，回车就变成对一段长文本做全局搜索；再叠加连续发送，微信 UI 进程会长时间
忙于搜索/重绘。因此这里做了几层保护：
  1. 注入前先探测窗口是否响应（IsHungAppWindow + SendMessageTimeout(WM_NULL)），
     无响应立刻失败返回，绝不再往一个已经卡住的窗口里塞键；
  2. 每次发送（含异常路径）最后都按 Esc 关闭搜索框、清掉搜索词，把焦点还给会话列表；
  3. 进程内单实例串行 + 最小发送间隔，两次发送不会交叠；
  4. 每一步都有步骤名与总时限，超时/失败的错误信息里直接写明卡在哪一步；
  5. Ctrl / Alt / Shift 在 finally 里显式抬起，不依赖 hotkey 内部的释放；
  6. 回车进会话后、粘正文前按一次 Esc：会话正常打开时是空操作，卡在搜索页时先关掉它，
     宁可"这次没发出去"，也不让正文变成搜索关键词；
  7. 枚举窗口取标题改用带超时的 SendMessageTimeout，微信无响应时不会把调用方一起卡住；
  8. 找不到窗口但微信进程还活着时不再尝试启动新实例，避免叠加第二个微信。
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from ctypes import wintypes

from .input_api import InputCore
from .paths import app_dir, is_frozen, resource, search_dirs

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# 必须声明 64 位原型：默认 restype=int 会把 HANDLE / 指针截断成 32 位，
# GlobalLock 返回的地址被截断后读取会直接 access violation。
_user32.OpenClipboard.argtypes = (wintypes.HWND,)
_user32.OpenClipboard.restype = wintypes.BOOL
_user32.CloseClipboard.argtypes = ()
_user32.CloseClipboard.restype = wintypes.BOOL
_user32.EmptyClipboard.argtypes = ()
_user32.EmptyClipboard.restype = wintypes.BOOL
_user32.GetClipboardData.argtypes = (wintypes.UINT,)
_user32.GetClipboardData.restype = wintypes.HANDLE
_user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
_user32.SetClipboardData.restype = wintypes.HANDLE
_kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
_kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
_kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
_kernel32.GlobalUnlock.restype = wintypes.BOOL
_kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)
_kernel32.GlobalFree.restype = wintypes.HGLOBAL
_user32.GetForegroundWindow.argtypes = ()
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
_user32.GetWindowTextLengthW.restype = ctypes.c_int
_user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
_user32.GetWindowTextW.restype = ctypes.c_int
_user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
_user32.GetClassNameW.restype = ctypes.c_int
_user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
_user32.GetWindowRect.restype = wintypes.BOOL
_user32.IsWindowVisible.argtypes = (wintypes.HWND,)
_user32.IsWindowVisible.restype = wintypes.BOOL
_user32.IsIconic.argtypes = (wintypes.HWND,)
_user32.IsIconic.restype = wintypes.BOOL
_user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
_user32.ShowWindow.restype = wintypes.BOOL
_user32.BringWindowToTop.argtypes = (wintypes.HWND,)
_user32.BringWindowToTop.restype = wintypes.BOOL
_user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
_user32.AttachThreadInput.restype = wintypes.BOOL
_kernel32.GetCurrentThreadId.argtypes = ()
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD

# 带超时的窗口消息探测（跨进程时 GetWindowText 可能被无响应的目标卡住）
WM_NULL = 0x0000
WM_GETTEXT = 0x000D
WM_GETTEXTLENGTH = 0x000E
SMTO_BLOCK = 0x0001
SMTO_ABORTIFHUNG = 0x0002

_user32.SendMessageTimeoutW.argtypes = (
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
)
_user32.SendMessageTimeoutW.restype = ctypes.c_size_t
_user32.IsHungAppWindow.argtypes = (wintypes.HWND,)
_user32.IsHungAppWindow.restype = wintypes.BOOL
_user32.IsWindow.argtypes = (wintypes.HWND,)
_user32.IsWindow.restype = wintypes.BOOL

TH32CS_SNAPPROCESS = 0x00000002


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


_kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
_kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_kernel32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
_kernel32.Process32FirstW.restype = wintypes.BOOL
_kernel32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
_kernel32.Process32NextW.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
_kernel32.CloseHandle.restype = wintypes.BOOL

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
SW_RESTORE = 9
SW_SHOW = 5
SW_HIDE = 0

# ---- 界面通道的节流与超时（改这里即可，不需要动脚本） ---- #
_PING_TIMEOUT_MS = 600          # 窗口响应探测超时：超过它就算"无响应"
_MIN_SEND_INTERVAL = 2.0        # 两次界面发送之间的最小间隔（秒）
_LOCK_WAIT = 10.0               # 等待"上一次发送结束"的最长时间（秒）
_RESET_ESC_TIMES = 2            # 收尾时按几次 Esc（第一次关搜索框，第二次兜底）
_RESET_ESC_GAP = 0.12           # 两次 Esc 之间的间隔（秒）
_MODIFIERS = ("ctrl", "alt", "shift")
_EDIT_PASTE_SETTLE = 0.28       # Ctrl+V 之后等界面吃掉粘贴的时间（秒）

_ui_lock = threading.Lock()     # 进程内单实例：两次界面发送不交叠
_last_ui_sent_at = 0.0          # 上一次界面发送结束的时刻（monotonic）

TITLE_OK = {"微信", "wechat", "weixin"}
MAIN_CLASSES = {"WeChatMainWndForPC", "WeChatMainWndForPC2"}
LOGIN_CLASSES = {"WeChatLoginWndForPC", "WeChatLoginWndForPC2"}


class NotifyError(RuntimeError):
    """告警发送失败，message 里带可执行的排查建议。"""


# --------------------------------------------------------------------------- #
# 剪贴板（纯 ctypes，不依赖 Qt）
# --------------------------------------------------------------------------- #
def _open_clipboard(retries: int = 20) -> bool:
    for _ in range(retries):
        if _user32.OpenClipboard(None):
            return True
        time.sleep(0.02)
    return False


def clipboard_get_text() -> str | None:
    """读当前剪贴板文本；没有文本或打不开返回 None。"""
    if not _open_clipboard():
        return None
    try:
        handle = _user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = _kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            _kernel32.GlobalUnlock(handle)
    finally:
        _user32.CloseClipboard()


def clipboard_set_text(text: str) -> None:
    if not _open_clipboard():
        raise NotifyError("剪贴板被其它程序占用，无法写入。请稍后重试或关闭剪贴板管理工具。")
    handle = 0
    transferred = False
    try:
        if not _user32.EmptyClipboard():
            raise NotifyError("清空剪贴板失败（可能被剪贴板管理软件锁定）。")
        data = text.encode("utf-16-le") + b"\x00\x00"
        handle = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            raise NotifyError("剪贴板内存分配失败。")
        ptr = _kernel32.GlobalLock(handle)
        if not ptr:
            raise NotifyError("剪贴板内存锁定失败。")
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            _kernel32.GlobalUnlock(handle)
        if not _user32.SetClipboardData(CF_UNICODETEXT, handle):
            raise NotifyError("写入剪贴板失败（SetClipboardData 返回 0）。")
        transferred = True
    finally:
        if handle and not transferred:
            try:
                _kernel32.GlobalFree(handle)
            except Exception:
                pass
        _user32.CloseClipboard()


# --------------------------------------------------------------------------- #
# 微信窗口
# --------------------------------------------------------------------------- #
def _window_title(hwnd: int, timeout_ms: int = 200) -> str:
    """带超时取窗口标题。

    直接用 GetWindowTextW 时，如果目标进程已经无响应，这个调用会把调用方也卡住；
    这里改用 SendMessageTimeout(WM_GETTEXT) + SMTO_ABORTIFHUNG，超时返回空串。
    """
    result = ctypes.c_size_t(0)
    ok = _user32.SendMessageTimeoutW(
        hwnd, WM_GETTEXTLENGTH, 0, 0, SMTO_ABORTIFHUNG,
        timeout_ms, ctypes.byref(result),
    )
    if not ok:
        return ""
    length = int(result.value)
    if length <= 0 or length > 512:
        return ""
    buf = ctypes.create_unicode_buffer(length + 2)
    ok = _user32.SendMessageTimeoutW(
        hwnd, WM_GETTEXT, length + 1,
        ctypes.cast(buf, ctypes.c_void_p).value or 0,
        SMTO_ABORTIFHUNG, timeout_ms, ctypes.byref(result),
    )
    return buf.value if ok else ""


def _window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    rect = wintypes.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return rect.left, rect.top, rect.right, rect.bottom


def _probe_responsive(hwnd: int, timeout_ms: int = _PING_TIMEOUT_MS) -> dict:
    """探测窗口消息循环是否还能及时响应（只读，不注入任何输入）。"""
    hung = bool(_user32.IsHungAppWindow(hwnd))
    result = ctypes.c_size_t(0)
    t0 = time.perf_counter()
    ok = _user32.SendMessageTimeoutW(
        hwnd, WM_NULL, 0, 0, SMTO_ABORTIFHUNG | SMTO_BLOCK,
        timeout_ms, ctypes.byref(result),
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {"ok": bool(ok), "hung": hung, "elapsed_ms": elapsed_ms}


def _require_responsive(hwnd: int, step: str) -> None:
    """无响应就直接失败返回，绝不再往卡住的窗口里注入按键。"""
    state = _probe_responsive(hwnd)
    if state["ok"] and not state["hung"]:
        return
    raise NotifyError(
        f"微信窗口无响应（IsHungAppWindow={state['hung']}，"
        f"消息探测 {state['elapsed_ms']:.0f}ms "
        f"{'通过' if state['ok'] else '超时'}），已在「{step}」中止，本次没有再注入按键。"
        "请等微信恢复或手动结束微信进程后重开；长期建议改用企业微信 webhook 通道。"
    )


def _pause(seconds: float, deadline: float, step: str) -> None:
    """分片睡眠，期间检查总时限，超时把"卡在哪一步"写进错误。"""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        if time.monotonic() > deadline:
            raise NotifyError(
                f"微信通道总时限已到：卡在「{step}」。"
                "已中止并松开按键，未继续发送。"
            )
        time.sleep(min(0.05, remaining))


def _wechat_process_running() -> bool:
    """扫描进程列表，判断 WeChat.exe / Weixin.exe 是否在运行。"""
    invalid = ctypes.c_void_p(-1).value
    snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or int(snap) == invalid:
        return False
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = _kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() in ("wechat.exe", "weixin.exe"):
                return True
            ok = _kernel32.Process32NextW(snap, ctypes.byref(entry))
        return False
    finally:
        _kernel32.CloseHandle(snap)


def _enum_wechat(kind: str) -> list[dict]:
    """枚举微信窗口。kind='main' 只取主界面，kind='login' 只取登录页。"""
    found: list[dict] = []
    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = (EnumProc, wintypes.LPARAM)

    def cb(hwnd, _lparam):
        cls = _window_class(hwnd)
        if kind == "login":
            if cls not in LOGIN_CLASSES:
                return True
        else:
            # 先按类名粗筛，避免对桌面上每个窗口都发消息取标题
            if not (cls in MAIN_CLASSES or "WeChat" in cls or "QWindowIcon" in cls):
                return True
        left, top, right, bottom = _window_rect(hwnd)
        w, h = right - left, bottom - top
        if w < 300 or h < 200:
            return True
        title = _window_title(hwnd)
        title_ok = title.strip().lower() in TITLE_OK
        if kind == "login":
            matched = cls in LOGIN_CLASSES
        else:
            # 微信 3.x 用 WeChatMainWndForPC*，微信 4.x(Weixin) 用 Qt51514QWindowIcon + 标题「微信」。
            # 不要求窗口可见：最小化到托盘时 IsWindowVisible=False，仍然是我们需要唤醒的窗口。
            matched = cls in MAIN_CLASSES or (
                title_ok and "Login" not in cls
                and ("QWindowIcon" in cls or "WeChat" in cls or cls in LOGIN_CLASSES)
            )
        if matched:
            found.append({
                "hwnd": int(hwnd), "title": title, "class": cls,
                "rect": (left, top, right, bottom), "size": (w, h),
                "visible": bool(_user32.IsWindowVisible(hwnd)),
                "minimized": bool(_user32.IsIconic(hwnd)),
            })
        return True

    _user32.EnumWindows(EnumProc(cb), 0)
    found.sort(key=lambda win: win["size"][0] * win["size"][1], reverse=True)
    return found


def find_wechat_windows() -> list[dict]:
    """枚举桌面上所有可见的微信主窗口（不含登录窗口）。"""
    return _enum_wechat("main")


def find_wechat_login_windows() -> list[dict]:
    """枚举微信登录窗口（用于给出"还没登录"的明确报错）。"""
    return _enum_wechat("login")


def find_wechat_exe() -> str:
    """从注册表与常见安装目录找 WeChat.exe / Weixin.exe。"""
    candidates: list[str] = []
    try:
        import winreg

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for base in (r"Software\Tencent\WeChat", r"Software\Tencent\Weixin"):
                for value in ("InstallPath", "InstallDir"):
                    try:
                        with winreg.OpenKey(hive, base) as key:
                            path, _ = winreg.QueryValueEx(key, value)
                        if path:
                            candidates.append(os.path.join(str(path), "WeChat.exe"))
                            candidates.append(os.path.join(str(path), "Weixin.exe"))
                    except OSError:
                        continue
    except Exception:
        pass
    for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA", "APPDATA"):
        base = os.environ.get(env)
        if not base:
            continue
        for sub in (r"Tencent\WeChat\WeChat.exe", r"Tencent\Weixin\Weixin.exe"):
            candidates.append(os.path.join(base, sub))
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return ""


def _activate(hwnd: int, timeout: float, core: InputCore | None = None) -> None:
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, SW_RESTORE)
    _user32.ShowWindow(hwnd, SW_SHOW)
    fg = _user32.GetForegroundWindow()
    tid_fg = _user32.GetWindowThreadProcessId(fg, None)
    tid_me = _kernel32.GetCurrentThreadId()
    attached = False
    try:
        if tid_fg and tid_fg != tid_me:
            attached = bool(_user32.AttachThreadInput(tid_me, tid_fg, True))
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            _user32.AttachThreadInput(tid_me, tid_fg, False)

    # 轮询等它真正到前台：从托盘还原/重绘时 0.2s 往往不够，过早注入会让输入排队
    wait_until = time.monotonic() + min(1.5, max(0.3, timeout))
    while time.monotonic() < wait_until:
        if _user32.GetForegroundWindow() == hwnd:
            break
        time.sleep(0.05)
    if _user32.GetForegroundWindow() != hwnd and not _user32.IsIconic(hwnd):
        # 兜底：点一下标题栏（安全区域）把它带到前台；复用传入的 core 避免泄露后台线程
        rect = _window_rect(hwnd)
        if rect is not None:
            left, top, right, bottom = rect
            if (left > -10000 and top > -10000
                    and (right - left) >= 160 and (bottom - top) >= 40):
                owned_core = None
                click_core = core
                if click_core is None:
                    owned_core = InputCore()
                    click_core = owned_core
                try:
                    click_core.move_to(left + 120, top + 12)
                    click_core.click()
                    time.sleep(0.3)
                finally:
                    if owned_core is not None:
                        try:
                            owned_core.close()
                        except Exception:
                            pass
    if _user32.GetForegroundWindow() != hwnd:
        raise NotifyError(
            f"微信窗口无法切到前台（{timeout:.0f}s 内）。"
            "可能被其它置顶窗口遮挡，或本程序没有前台权限。"
            "请手动点一下微信窗口，确认它完整可见后重试。"
        )


# --------------------------------------------------------------------------- #
# 告警器
# --------------------------------------------------------------------------- #
WEBHOOK_NAME = "wechat_webhook.txt"


def webhook_candidates() -> list[str]:
    """wechat_webhook.txt 的候选路径（按优先级、已去重）。

    顺序：程序目录（exe 同目录；源码运行是 outputs/）→ 资源目录（_MEIPASS）→
    打包布局上层的 outputs/（兼容 outputs/dist/<name>/YoloScreenDetector.exe
    这种「exe 比源码 outputs/ 深两层」的布局）。打包后用户把文件放在 exe
    旁边即可，不需要塞进 _internal。
    """
    out: list[str] = []
    for base in search_dirs():
        out.append(os.path.join(base, WEBHOOK_NAME))
    if is_frozen():
        base = app_dir()
        for _ in range(3):
            parent = os.path.dirname(base)
            if not parent or parent == base:
                break
            base = parent
            if os.path.basename(base).lower() == "outputs":
                out.append(os.path.join(base, WEBHOOK_NAME))
                break
    seen: set[str] = set()
    uniq: list[str] = []
    for path in out:
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            uniq.append(path)
    return uniq


def resolve_webhook() -> dict:
    """解析当前生效的 webhook，返回 url / source / path / candidates。

    source 为 "env"（环境变量）、"file"（配置文件）或 ""（都没有）。
    candidates 是实际尝试过的路径，用于日志里说清「为什么没配上」。
    """
    env = os.environ.get("YSD_WECHAT_WEBHOOK", "").strip()
    candidates = webhook_candidates()
    if env:
        return {"url": env, "source": "env", "path": "", "candidates": candidates}
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                for line in fh:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        return {"url": line, "source": "file", "path": path,
                                "candidates": candidates}
        except OSError:
            continue
    return {"url": "", "source": "", "path": "", "candidates": candidates}


def describe_webhook() -> str:
    """一句话说明 webhook 状态，带命中的路径或尝试过的路径。"""
    info = resolve_webhook()
    if info["url"]:
        if info["source"] == "env":
            return "已配置（环境变量 YSD_WECHAT_WEBHOOK）"
        return f"已配置（{info['path']}）"
    tried = "、".join(info["candidates"]) or "（无候选路径）"
    return f"未配置（已尝试：{tried}；也可设置环境变量 YSD_WECHAT_WEBHOOK）"


class WeChatNotifier:
    """脚本里的 `wechat` 对象。

    wechat.send("告警内容", to="文件传输助手")            # 有 webhook 走 webhook，否则界面模拟
    wechat.send("告警内容", to="张三", webhook="https://...")
    wechat.send_text(...)  # 同 send
    wechat.webhook_configured() -> str  # 当前生效的 webhook（空串表示没有）
    wechat.webhook_info() -> dict       # url / source / path / candidates
    """

    CONFIG_FILE = resource(WEBHOOK_NAME)   # 兼容字段：主候选路径

    def __init__(self, core: InputCore | None = None) -> None:
        self._core = core or InputCore()

    # ---- 配置 ---- #
    def webhook_info(self) -> dict:
        return resolve_webhook()

    def webhook_configured(self) -> str:
        return str(resolve_webhook()["url"])

    # ---- 对外入口 ---- #
    def send(self, text: str, to: str = "文件传输助手", timeout: float = 20.0,
             webhook: str | None = None) -> dict:
        t0 = time.time()
        text = str(text)
        if not text.strip():
            raise NotifyError("消息内容为空，未发送。")
        hook = (webhook or "").strip() or self.webhook_configured()
        if hook:
            self._send_webhook(hook, text, timeout)
            return {"channel": "webhook", "target": to, "elapsed_ms": int((time.time() - t0) * 1000),
                    "delivered": True}
        if getattr(self._core, "backend", "foreground") != "foreground":
            raise NotifyError(
                "非前台 SendInput 模式下已禁用微信桌面 UI 模拟注入（防串口误发至游戏机）；请配置企业微信 Webhook。"
            )
        return self._send_ui(text, to, timeout, t0)

    send_text = send

    def send_file(self, path: str, to: str = "文件传输助手", timeout: float = 20.0) -> dict:
        raise NotifyError(
            "当前版本只支持发送文本消息，不支持图片/文件。"
            "需要发文件请用 webhook 通道（企业微信群机器人支持 image/file 类型），或手动发送。"
        )

    # ---- 企业微信 webhook ---- #
    @staticmethod
    def _send_webhook(url: str, text: str, timeout: float) -> None:
        parsed = urllib.parse.urlparse(str(url or "").strip())
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise NotifyError(f"webhook 地址无效（仅允许 http/https URL）: {url!r}")
        try:
            eff_timeout = float(timeout)
        except (TypeError, ValueError):
            eff_timeout = 20.0
        if not math.isfinite(eff_timeout):
            eff_timeout = 20.0
        eff_timeout = max(1.0, min(60.0, eff_timeout))
        payload = json.dumps({"msgtype": "text", "text": {"content": text}},
                             ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                body = resp.read(65536).decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            try:
                exc.close()
            except Exception:
                pass
            raise NotifyError(f"webhook 返回 HTTP {exc.code}，请检查地址是否完整、机器人是否被移出群。") from exc
        except Exception as exc:
            raise NotifyError(f"webhook 请求失败: {type(exc).__name__}: {exc}") from exc
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise NotifyError(f"webhook 返回内容不是 JSON: {body[:200]!r}") from exc
        if not isinstance(data, dict):
            raise NotifyError(f"webhook 返回 JSON 格式异常（非对象）: {body[:200]!r}")
        if data.get("errcode", 0) != 0:
            raise NotifyError(
                f"webhook 返回错误 errcode={data.get('errcode')} errmsg={data.get('errmsg')}；"
                "常见原因：webhook key 失效、机器人被移出群、群已解散。"
            )

    # ---- 微信界面模拟 ---- #
    def _send_ui(self, text: str, to: str, timeout: float, t0: float) -> dict:
        global _last_ui_sent_at

        deadline = time.monotonic() + max(3.0, timeout)
        steps: list[str] = []

        # 单实例串行：两次发送宁可排队/失败，也不能让 Ctrl+F / Ctrl+V 交叠
        if not _ui_lock.acquire(timeout=min(_LOCK_WAIT, max(1.0, timeout))):
            raise NotifyError(
                "另一次微信界面发送还没结束（通道单实例串行），本次已放弃，"
                "避免两次注入交叠把微信界面搞乱。请稍后重试。"
            )
        reset_done = False
        try:
            gap = time.monotonic() - _last_ui_sent_at
            if gap < _MIN_SEND_INTERVAL:
                steps.append("等待最小发送间隔")
                _pause(_MIN_SEND_INTERVAL - gap, deadline, "等待最小发送间隔")

            hwnd = self._ensure_window(deadline)
            steps.append("发送前检查窗口响应")
            _require_responsive(hwnd, "发送前检查窗口响应")

            _activate(hwnd, timeout, core=self._core)
            steps.append("唤醒并复查窗口响应")
            _require_responsive(hwnd, "唤醒窗口后复查响应")

            backup = clipboard_get_text()
            restored = False
            reset_ok = False
            try:
                self._search_contact(to, hwnd, deadline, steps)
                self._close_search(hwnd, deadline)
                steps.append("关闭搜索框")
                self._paste_and_enter(text, hwnd, deadline, steps)
            finally:
                # 无论成功失败：关搜索框、清搜索词、焦点离开搜索框、抬起修饰键
                try:
                    reset_ok = self._reset_ui(hwnd)
                except Exception:
                    reset_ok = False
                reset_done = True
                # 只有确实读到文本备份时才回写；原实现会把"图片/文件剪贴板"清成空文本
                if backup is not None:
                    try:
                        clipboard_set_text(backup)
                        restored = True
                    except NotifyError:
                        pass
                _last_ui_sent_at = time.monotonic()

            return {
                "channel": "ui",
                "target": to,
                "elapsed_ms": int((time.time() - t0) * 1000),
                "delivered": "unknown",  # 微信界面不提供可读的发送结果，见 README
                "clipboard_restored": restored,
                "ui_reset": reset_ok,
                "steps": steps,
            }
        finally:
            # 还没走到复位流程就失败了（例如窗口无响应）：仍然显式抬起修饰键，
            # 清掉上一次发送被强杀时可能残留的 Ctrl / Alt / Shift
            if not reset_done:
                self._release_modifiers()
            _last_ui_sent_at = max(_last_ui_sent_at, time.monotonic())
            _ui_lock.release()

    def _ensure_window(self, deadline: float) -> int:
        windows = find_wechat_windows()
        if windows:
            return windows[0]["hwnd"]

        if find_wechat_login_windows():
            raise NotifyError(
                "微信停在扫码登录页，没有可用的主界面。请先在微信里完成登录，"
                "让主界面（聊天列表）可见后重试。"
            )

        exe = find_wechat_exe()
        if exe:
            # 进程还活着但枚举不到主窗口：多半是窗口卡住/托盘状态下识别失败。
            # 这时候再启动一个实例只会叠加，明确报错让用户自己处理。
            if _wechat_process_running():
                raise NotifyError(
                    "微信进程正在运行，但找不到可操作的主窗口（可能界面已卡住，"
                    "或收在托盘且窗口枚举失败）。为避免叠加第二个微信实例，本次不再启动。"
                    "请手动点开微信、确认界面能正常操作后重试；"
                    "若已彻底无响应，请在任务管理器结束微信后重开。"
                )
            try:
                subprocess.Popen([exe], close_fds=True)
            except OSError as exc:
                raise NotifyError(f"找到微信但启动失败: {exe}（{exc}）") from exc
            while time.monotonic() < deadline:
                time.sleep(0.4)
                windows = find_wechat_windows()
                if windows:
                    return windows[0]["hwnd"]
                if find_wechat_login_windows():
                    raise NotifyError(
                        "微信已启动，但停在扫码登录页。请先手动完成登录后重试。"
                    )
            raise NotifyError(
                "微信已启动但没等到主窗口。"
                "请确认已登录，并让微信主界面保持可见后重试。"
            )
        raise NotifyError(
            "没有找到微信窗口，也没有在注册表/常见安装目录找到 WeChat.exe。"
            "请确认已安装并登录微信桌面版；若装在绿色版目录，请手动打开微信后重试。"
        )

    def _require_foreground(self, hwnd: int, deadline: float, step: str) -> None:
        """每一步注入前确认微信还活着、还在前台、还能响应。"""
        if not _user32.IsWindow(hwnd):
            raise NotifyError(f"微信窗口已消失（卡在「{step}」），已中止，未继续注入。")
        if _user32.GetForegroundWindow() == hwnd:
            return
        if time.monotonic() > deadline:
            raise NotifyError(
                f"微信通道总时限已到：卡在「{step}」，微信不在前台，"
                "输入可能打到别的窗口，已中止。"
            )
        _activate(hwnd, max(1.0, deadline - time.monotonic()), core=self._core)
        if _user32.GetForegroundWindow() != hwnd:
            raise NotifyError(
                f"「{step}」失败：微信无法切回前台，已中止，未继续注入。"
            )

    def _search_contact(self, to: str, hwnd: int, deadline: float,
                        steps: list[str]) -> None:
        steps.append("打开搜索框")
        self._require_foreground(hwnd, deadline, "打开搜索框")
        _require_responsive(hwnd, "打开搜索框")
        self._core.hotkey("ctrl", "f")
        _pause(0.45, deadline, "打开搜索框")

        steps.append("粘贴联系人名")
        self._require_foreground(hwnd, deadline, "粘贴联系人名")
        _require_responsive(hwnd, "粘贴联系人名")
        clipboard_set_text(to)  # 粘贴，避免逐字输入被输入法干扰
        self._core.hotkey("ctrl", "v")
        _pause(0.70, deadline, "等待搜索结果")

        steps.append("回车进入会话")
        self._require_foreground(hwnd, deadline, "回车进入会话")
        _require_responsive(hwnd, "回车进入会话")
        self._core.tap("enter")
        _pause(0.70, deadline, "进入会话")

    def _close_search(self, hwnd: int, deadline: float) -> None:
        """回车之后、粘正文之前按一次 Esc。

        会话正常打开时搜索框已经自动关闭，这一次 Esc 是空操作；
        如果搜索没命中（还停在搜索页），Esc 会先关掉它——宁可这次没发出去，
        也不让下一段告警正文被粘进搜索框、回车变成对长文本的全局搜索。
        """
        _pause(0.12, deadline, "确认会话已打开")
        if not _user32.IsWindow(hwnd):
            return
        if _user32.GetForegroundWindow() != hwnd:
            return  # 前台已不是微信，这时的 Esc 会打到别人的窗口，宁可不发
        try:
            if not _probe_responsive(hwnd)["ok"]:
                return  # 已无响应，不再往里塞键
        except Exception:
            return
        self._core.tap("esc")

    def _paste_and_enter(self, text: str, hwnd: int, deadline: float,
                         steps: list[str]) -> None:
        steps.append("粘贴消息正文")
        self._require_foreground(hwnd, deadline, "粘贴消息正文")
        _require_responsive(hwnd, "粘贴消息正文")
        clipboard_set_text(text)
        _pause(0.1, deadline, "粘贴消息正文")
        self._core.hotkey("ctrl", "v")
        _pause(_EDIT_PASTE_SETTLE, deadline, "等待粘贴完成")

        steps.append("回车发送")
        self._require_foreground(hwnd, deadline, "回车发送")
        _require_responsive(hwnd, "回车发送")
        self._core.tap("enter")
        _pause(0.25, deadline, "回车发送")

    def _release_modifiers(self) -> bool:
        """显式抬起 Ctrl / Alt / Shift。发送失败、被中断时也一定要走这里。"""
        ok = True
        for key in _MODIFIERS:
            try:
                self._core.key_up(key)
            except Exception:
                ok = False
        return ok

    def _reset_ui(self, hwnd: int) -> bool:
        """把微信恢复到干净状态：抬起修饰键、Esc 关搜索框并清掉搜索词。

        返回是否完整执行（前台已不是微信或窗口已无响应时会跳过 Esc，
        避免把 Esc 打到别的程序、或继续往卡住的窗口里塞消息）。
        """
        ok = self._release_modifiers()
        if not _user32.IsWindow(hwnd):
            return False
        if _user32.GetForegroundWindow() != hwnd:
            return False
        if not _probe_responsive(hwnd)["ok"]:
            return False
        for _ in range(_RESET_ESC_TIMES):
            try:
                self._core.tap("esc")
            except Exception:
                ok = False
            time.sleep(_RESET_ESC_GAP)
        return ok
