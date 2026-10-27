"""Windows 原生 Chrome F11 浏览器全屏输入。

浏览器级 F11 属于 Chrome UI，Playwright 的 page.keyboard 只可靠地向页面派发
键盘事件，不能作为 F11 的稳定实现。此模块通过 Win32 SendInput 发虚拟键，但只在
唯一匹配当前页面标题的 Chrome 前台窗口上执行，避免误操作用户日常浏览器。
"""

import ctypes
import os
import time
from ctypes import wintypes
from dataclasses import asdict, dataclass

VK_F11 = 0x7A
KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1
SW_RESTORE = 9
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
MONITOR_DEFAULTTONEAREST = 2
MONITORINFOF_PRIMARY = 0x00000001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
DISPLAY_TARGETS = ("primary", "secondary")
BROWSER_EXECUTABLES = frozenset({"chrome.exe", "msedge.exe"})

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)


class MOUSEINPUT(ctypes.Structure):
    """Win32 INPUT 联合体的鼠标事件分支（本模块只用键盘分支，保留以完整定义 INPUT）。"""
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    """Win32 键盘事件：wVk 为虚拟键码，dwFlags 置 KEYEVENTF_KEYUP 表示释放。"""
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    """Win32 INPUT 联合体的硬件事件分支（占位，保持 INPUT 布局与 SDK 一致）。"""
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]  # noqa: RUF012 - ctypes 协议字段，运行时按类属性读取


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", INPUT_UNION)]


class MONITORINFOEXW(ctypes.Structure):
    """显示器信息：含设备名、边界矩形、工作区矩形与主屏标志。"""
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
    ctypes.POINTER(wintypes.RECT), wintypes.LPARAM,
)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = wintypes.HMONITOR
user32.EnumDisplayMonitors.argtypes = [
    wintypes.HDC, ctypes.POINTER(wintypes.RECT), MONITORENUMPROC, wintypes.LPARAM,
]
user32.EnumDisplayMonitors.restype = wintypes.BOOL
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL


@dataclass(frozen=True)
class WindowSnapshot:
    hwnd: int
    title: str
    rect: tuple[int, int, int, int]
    foreground: bool

    def to_dict(self) -> dict:
        """转成可 JSON 序列化的快照 dict。"""
        return asdict(self)


@dataclass(frozen=True)
class MonitorSnapshot:
    device: str
    rect: tuple[int, int, int, int]
    work_rect: tuple[int, int, int, int]
    is_primary: bool

    def to_dict(self) -> dict:
        """转成可 JSON 序列化的显示器快照 dict。"""
        return asdict(self)


def _hwnd_value(hwnd: int | wintypes.HWND | None) -> int:
    """把句柄统一转成 int（None 记为 0）；非法值抛 RuntimeError。"""
    if hwnd is None:
        return 0
    try:
        return int(hwnd)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("invalid window handle") from exc


def _window_text(hwnd: int) -> str:
    """读窗口标题；无标题（长度 0）时返回空串。"""
    size = user32.GetWindowTextLengthW(hwnd) + 1
    if size <= 1:
        return ""
    buf = ctypes.create_unicode_buffer(size)
    user32.GetWindowTextW(hwnd, buf, size)
    return buf.value


def _window_class(hwnd: int) -> str:
    """读窗口类名；Chrome/Edge 顶层窗口类均为 'Chrome_WidgetWin_1'。"""
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value


def _process_executable(hwnd: int) -> str:
    """返回顶层窗口所属进程的可执行文件名；权限不足时安全地视为非浏览器。"""
    process_id = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, process_id.value)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32_768)
        size = wintypes.DWORD(len(buf))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value).casefold()
    finally:
        kernel32.CloseHandle(handle)


def snapshot(hwnd: int) -> WindowSnapshot:
    """取窗口快照：句柄、标题、矩形与是否前台；GetWindowRect 失败抛 WinError。"""
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise ctypes.WinError(ctypes.get_last_error())
    return WindowSnapshot(
        hwnd=_hwnd_value(hwnd),
        title=_window_text(hwnd),
        rect=(rect.left, rect.top, rect.right, rect.bottom),
        foreground=_hwnd_value(user32.GetForegroundWindow()) == _hwnd_value(hwnd),
    )


def _rect_tuple(rect: wintypes.RECT) -> tuple[int, int, int, int]:
    """把 Win32 RECT 转成 (left, top, right, bottom) 四元组。"""
    return (rect.left, rect.top, rect.right, rect.bottom)


def _monitor_snapshot(monitor: wintypes.HMONITOR) -> MonitorSnapshot:
    """读取单个显示器信息并转成 MonitorSnapshot；失败抛 WinError。"""
    info = MONITORINFOEXW(cbSize=ctypes.sizeof(MONITORINFOEXW))
    if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    return MonitorSnapshot(
        device=info.szDevice,
        rect=_rect_tuple(info.rcMonitor),
        work_rect=_rect_tuple(info.rcWork),
        is_primary=bool(info.dwFlags & MONITORINFOF_PRIMARY),
    )


def monitor_for_window(hwnd: int) -> MonitorSnapshot:
    """返回窗口当前归属的显示器，包含主屏判据与可用工作区。"""
    monitor = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    if not monitor:
        raise ctypes.WinError(ctypes.get_last_error())
    return _monitor_snapshot(monitor)


# F11 全屏判据的容差（设备像素）。上界必须小于 Chrome 标题栏高度（100% 缩放下约
# 31px），否则 launch_mode=app 的无标签栏窗口在「最大化 + 任务栏自动隐藏」时会被
# 误判成全屏；下界只需吸收 DPI 缩放取整。要收紧就改成比对进入全屏时记录的矩形。
FULLSCREEN_CLIENT_TOLERANCE_PX = 16


def client_size(hwnd: int) -> tuple[int, int]:
    """返回窗口客户区尺寸（设备像素）；GetClientRect 失败抛 WinError。"""
    rect = wintypes.RECT()
    if not user32.GetClientRect(_hwnd_value(hwnd), ctypes.byref(rect)):
        raise ctypes.WinError(ctypes.get_last_error())
    return rect.right - rect.left, rect.bottom - rect.top


def measure_browser_fullscreen(hwnd: int) -> dict:
    """只读判定窗口是否已处于浏览器级 F11 全屏（不发按键、不夺前台）。

    判据是「客户区高度 >= 所属显示器高度 - 容差」：F11 全屏是无边框铺满整块屏，
    而窗口态/最大化都要让出标题栏与标签栏（实测 1920x1080 上正片 client-area
    771/808 对全屏 1080，缺口 270-310 像素），两个状态在几何上相距很远。
    """
    monitor = monitor_for_window(hwnd)
    width, height = client_size(hwnd)
    monitor_height = monitor.rect[3] - monitor.rect[1]
    return {
        "hwnd": _hwnd_value(hwnd),
        "fullscreen": height >= monitor_height - FULLSCREEN_CLIENT_TOLERANCE_PX,
        "client_width": width,
        "client_height": height,
        "monitor_height": monitor_height,
        "monitor": monitor.to_dict(),
    }


def enumerate_monitors() -> list[MonitorSnapshot]:
    """枚举 Windows 显示器；返回 device、边界、工作区与主屏标记。"""
    monitors: list[MonitorSnapshot] = []

    @MONITORENUMPROC
    def collect(monitor: wintypes.HMONITOR, _hdc: wintypes.HDC,
                _rect: object, _lparam: int) -> bool:
        """EnumDisplayMonitors 回调：收集每个显示器后返回 True 继续枚举。"""
        monitors.append(_monitor_snapshot(monitor))
        return True

    if not user32.EnumDisplayMonitors(None, None, collect, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return monitors


def target_monitor(display_target: str) -> MonitorSnapshot:
    """选择唯一的目标显示器；副屏有多个时拒绝猜测。"""
    monitors = enumerate_monitors()
    matches = [monitor for monitor in monitors if monitor.is_primary == (display_target == "primary")]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise RuntimeError(f"{display_target}_display_not_found")
    raise RuntimeError(f"ambiguous_{display_target}_display")


def position_window_on_monitor(hwnd: int, target: MonitorSnapshot) -> dict:
    """把目标浏览器完整放入指定显示器工作区，并以 Win32 归属判据复核。"""
    before = snapshot(hwnd)
    current = monitor_for_window(hwnd)
    if current.device.casefold() == target.device.casefold():
        return {
            "moved": False,
            "hwnd": before.hwnd,
            "rect": before.rect,
            "is_primary": current.is_primary,
            "monitor": current.to_dict(),
        }

    width = min(before.rect[2] - before.rect[0], target.work_rect[2] - target.work_rect[0])
    height = min(before.rect[3] - before.rect[1], target.work_rect[3] - target.work_rect[1])
    x = target.work_rect[0] + max(0, (target.work_rect[2] - target.work_rect[0] - width) // 2)
    y = target.work_rect[1] + max(0, (target.work_rect[3] - target.work_rect[1] - height) // 2)
    if not user32.SetWindowPos(hwnd, None, x, y, width, height, SWP_NOZORDER | SWP_NOACTIVATE):
        raise ctypes.WinError(ctypes.get_last_error())
    after = snapshot(hwnd)
    landed = monitor_for_window(hwnd)
    return {
        "moved": True,
        "hwnd": after.hwnd,
        "rect": after.rect,
        "is_primary": landed.is_primary,
        "monitor": landed.to_dict(),
    }


def position_unique_chrome_window(expected_title: str, display_target: str) -> dict:
    """将唯一标题匹配的浏览器定位到目标显示器，拒绝模糊窗口或副屏选择。"""
    if display_target not in DISPLAY_TARGETS:
        return {"ok": False, "reason": "invalid_display_target", "choices": list(DISPLAY_TARGETS)}
    if not expected_title:
        return {"ok": False, "reason": "empty_window_title", "candidates": []}
    candidates = chrome_windows(expected_title)
    if len(candidates) != 1:
        return {
            "ok": False,
            "reason": "window_identity",
            "candidates": [candidate.to_dict() for candidate in candidates],
        }
    try:
        target = target_monitor(display_target)
    except RuntimeError as exc:
        return {
            "ok": False,
            "reason": str(exc),
            "display_target": display_target,
            "monitors": [monitor.to_dict() for monitor in enumerate_monitors()],
        }
    result = position_window_on_monitor(candidates[0].hwnd, target)
    return {
        "ok": result["monitor"]["device"].casefold() == target.device.casefold(),
        "display_target": display_target,
        **result,
    }


def position_window_on_primary(hwnd: int) -> dict:
    """兼容旧调用：将窗口放入主屏。"""
    return position_window_on_monitor(hwnd, target_monitor("primary"))


def position_unique_chrome_window_on_primary(expected_title: str) -> dict:
    """兼容旧调用：将唯一浏览器窗口放入主屏。"""
    return position_unique_chrome_window(expected_title, "primary")


def chrome_windows(expected_title: str) -> list[WindowSnapshot]:
    """列出标题包含 expected_title 的可见顶层 Chrome 窗口。"""
    expected = expected_title.casefold()
    candidates: list[int] = []

    @WNDENUMPROC
    def collect(hwnd: int, _lparam: int) -> bool:
        """EnumWindows 回调：只收集可见的 Chrome/Edge 顶层窗口；返回 True 继续枚举。"""
        if not user32.IsWindowVisible(hwnd) or _window_class(hwnd) != "Chrome_WidgetWin_1":
            return True
        # VS Code、Lark 等也使用 Chrome_WidgetWin_1。标题里恰好出现 Netflix 时，
        # 旧的子串匹配会把它们算成 F11 候选，导致安全拒绝或（若唯一）误发系统输入。
        # 进程名再收紧到真实 Chrome/Edge，标题唯一性与前台校验仍然保留。
        if _process_executable(_hwnd_value(hwnd)) not in BROWSER_EXECUTABLES:
            return True
        if expected in _window_text(hwnd).casefold():
            candidates.append(_hwnd_value(hwnd))
        return True

    user32.EnumWindows(collect, 0)
    return [snapshot(hwnd) for hwnd in candidates]


def _thread_id_for_window(hwnd: int) -> int:
    """取创建该窗口的线程 ID（AttachThreadInput 需要）。"""
    process_id = wintypes.DWORD()
    return _hwnd_value(user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id)))


def _force_foreground(hwnd: int) -> None:
    """Windows 前台锁生效时，临时附加输入队列后再置前。"""
    current_thread = kernel32.GetCurrentThreadId()
    foreground_hwnd = _hwnd_value(user32.GetForegroundWindow())
    threads = {
        _thread_id_for_window(hwnd),
        _thread_id_for_window(foreground_hwnd) if foreground_hwnd else 0,
    }
    attached: list[int] = []
    try:
        for thread_id in threads:
            if (
                thread_id
                and thread_id != current_thread
                and user32.AttachThreadInput(current_thread, thread_id, True)
            ):
                attached.append(thread_id)
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.3)
    finally:
        for thread_id in attached:
            user32.AttachThreadInput(current_thread, thread_id, False)


def focus_unique_chrome_window(expected_title: str) -> WindowSnapshot | None:
    """将唯一标题匹配的 Chrome 窗口置前；多窗口匹配时拒绝发送 F11。"""
    candidates = chrome_windows(expected_title)
    if len(candidates) != 1:
        return None

    hwnd = candidates[0].hwnd
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.3)
    snap = snapshot(hwnd)
    if snap.foreground:
        return snap
    _force_foreground(hwnd)
    snap = snapshot(hwnd)
    return snap if snap.foreground else None


def send_f11(hwnd: int) -> None:
    """仅对已在前台的指定窗口发送 F11，拒绝把系统输入发给其他应用。"""
    if _hwnd_value(user32.GetForegroundWindow()) != hwnd:
        raise RuntimeError("target Chrome window is no longer foreground")

    events = (INPUT * 2)()
    events[0].type = INPUT_KEYBOARD
    events[0].ki = KEYBDINPUT(wVk=VK_F11)
    events[1].type = INPUT_KEYBOARD
    events[1].ki = KEYBDINPUT(wVk=VK_F11, dwFlags=KEYEVENTF_KEYUP)
    sent = user32.SendInput(len(events), events, ctypes.sizeof(INPUT))
    if sent != len(events):
        raise ctypes.WinError(ctypes.get_last_error())
