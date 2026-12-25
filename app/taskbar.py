"""One Windows taskbar cue, restricted to this workbench's own main window."""

import ctypes
from ctypes import wintypes
import sys


class _FlashInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND), ("dwFlags", wintypes.DWORD),
                ("uCount", wintypes.UINT), ("dwTimeout", wintypes.DWORD)]


def _owner(api, hwnd):
    pid = wintypes.DWORD()
    api.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _main_window(api, pid):
    # The Tauri child also hosts Grid Lab and startup. Never target a title
    # match in a different running workbench, a lab, or a browser window.
    matches = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def collect(hwnd, _):
        if _owner(api, hwnd) == pid and api.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(128)
            api.GetWindowTextW(hwnd, title, len(title))
            if title.value == "美股網格工作台":
                matches.append(hwnd)
        return True

    api.EnumWindows(collect, 0)
    return matches[0] if len(matches) == 1 else None


def _request(api, pid, hwnd):
    if not hwnd or _owner(api, hwnd) != pid:
        return "unavailable"
    if api.GetForegroundWindow() == hwnd and not api.IsIconic(hwnd):
        return "foreground"
    # FLASHW_TRAY, one flash. The return value describes previous activity,
    # not delivery. No activation, focus changes, sound, or account details.
    info = _FlashInfo(ctypes.sizeof(_FlashInfo), hwnd, 0x00000002, 1, 0)
    api.FlashWindowEx(ctypes.byref(info))
    return "requested"


def notify(pid, hwnd=None):
    if sys.platform != "win32" or not pid:
        return "unavailable"
    api = ctypes.WinDLL("user32", use_last_error=True)
    api.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    api.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    api.IsWindowVisible.argtypes = api.IsIconic.argtypes = [wintypes.HWND]
    api.GetForegroundWindow.restype = wintypes.HWND
    api.FlashWindowEx.argtypes = [ctypes.POINTER(_FlashInfo)]
    return _request(api, pid, _main_window(api, pid) if hwnd is None else hwnd)
