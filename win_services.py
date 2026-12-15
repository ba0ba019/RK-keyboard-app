"""
Các dịch vụ Windows thuần bản địa (ctypes + winreg + PIL + numpy) cho RK98 RGB Studio:
- SingleInstanceGuard (chống mở trùng 2 cửa sổ, tự khôi phục cửa sổ đang chạy)
- System Tray Icon (NIM_MODIFY tooltip, click mở nhanh, Menu chuột phải kèm Submenu Độ sáng & Hiệu ứng)
- Global Hotkeys (Ctrl+Alt+1..4 đổi Profile, Ctrl+Alt+0 Bật/Tắt LED)
- App-Sync (nhận diện ứng dụng active) & Idle Dimming
- CPU / RAM Monitor, Windows Core Audio Peak Meter (tự chuyển thiết bị âm thanh mặc định)
- AmbilightSampler chạy luồng nền không làm khựng giao diện + WpmTracker nâng cao
- Khởi động cùng Windows (Registry HKCU Run)
"""

from __future__ import annotations

import collections
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
import shutil
import subprocess
import sys
import threading
import time
import winreg
from typing import Callable, Deque, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageGrab


# ============================================================================
# TẠO ICON SYSTEM TRAY (.ICO) BẰNG PILLOW
# ============================================================================

def ensure_tray_icon_file(ico_path: str) -> str:
    """Tạo tệp icon 32x32 cho System Tray nếu chưa tồn tại."""
    if os.path.exists(ico_path):
        return ico_path

    img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle((1, 4, 30, 27), radius=5, fill=(18, 24, 36, 255), outline=(56, 189, 248, 255), width=2)
    draw.rectangle((4, 21, 12, 24), fill=(255, 60, 80, 255))
    draw.rectangle((12, 21, 20, 24), fill=(34, 197, 94, 255))
    draw.rectangle((20, 21, 27, 24), fill=(56, 189, 248, 255))
    for row_y in (8, 14):
        for col_x in (5, 10, 15, 20, 25):
            draw.rectangle((col_x, row_y, col_x + 3, row_y + 3), fill=(226, 232, 240, 235))

    os.makedirs(os.path.dirname(ico_path), exist_ok=True)
    img.save(ico_path, format="ICO", sizes=[(32, 32), (16, 16)])
    return ico_path


# ============================================================================
# WIN32 CONSTANTS, STRUCTS & SIGNATURES (64-BIT SAFE)
# ============================================================================

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_QUIT = 0x0012
WM_HOTKEY = 0x0312
WM_USER = 0x0400
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205

WM_TRAYICON = WM_USER + 20
WM_UPDATE_HOTKEYS = WM_USER + 21
WM_UPDATE_TIP = WM_USER + 22

HWND_BROADCAST = 0xFFFF
ERROR_ALREADY_EXISTS = 183
SW_RESTORE = 9

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040

MF_STRING = 0x00000000
MF_GRAYED = 0x00000001
MF_CHECKED = 0x00000008
MF_POPUP = 0x00000010
MF_SEPARATOR = 0x00000800
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000

ID_CMD_OPEN = 1000
ID_CMD_TOGGLE_LED = 1001
ID_CMD_RECONNECT = 1002
ID_CMD_EXIT = 1003
ID_CMD_PROFILE_BASE = 2000
ID_CMD_SMART_BASE = 3000
ID_CMD_BRIGHT_BASE = 4000

SMART_MENU_ITEMS: List[Tuple[str, str]] = [
    ("off", "Tắt (Điều khiển thường)"),
    ("audio", "Sóng nhạc hình Sin"),
    ("ambilight", "Screen Ambilight"),
    ("sysmon", "Giám sát CPU / RAM"),
    ("gpu", "LED theo GPU Usage"),
    ("pomodoro", "Đồng hồ Pomodoro"),
    ("wpm", "Tốc độ gõ WPM"),
]

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", POINT),
    ]


_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE

_kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.CreateMutexW.restype = ctypes.c_void_p

_kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
_kernel32.CloseHandle.restype = wintypes.BOOL

_user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
_user32.RegisterWindowMessageW.restype = wintypes.UINT

_user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
_user32.FindWindowW.restype = wintypes.HWND

_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL

_user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
_user32.RegisterClassExW.restype = wintypes.ATOM

_user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
_user32.UnregisterClassW.restype = wintypes.BOOL

_user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
]
_user32.CreateWindowExW.restype = wintypes.HWND

_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.restype = wintypes.BOOL

_user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.DefWindowProcW.restype = LRESULT

_user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_user32.GetMessageW.restype = wintypes.BOOL

_user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
_user32.TranslateMessage.restype = wintypes.BOOL

_user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
_user32.DispatchMessageW.restype = LRESULT

_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostMessageW.restype = wintypes.BOOL

_user32.PostQuitMessage.argtypes = [ctypes.c_int]
_user32.PostQuitMessage.restype = None

_user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
_user32.LoadImageW.restype = ctypes.c_void_p

_user32.DestroyIcon.argtypes = [wintypes.HICON]
_user32.DestroyIcon.restype = wintypes.BOOL

_user32.CreatePopupMenu.argtypes = []
_user32.CreatePopupMenu.restype = wintypes.HMENU

_user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
_user32.AppendMenuW.restype = wintypes.BOOL

_user32.DestroyMenu.argtypes = [wintypes.HMENU]
_user32.DestroyMenu.restype = wintypes.BOOL

_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL

_user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
_user32.GetCursorPos.restype = wintypes.BOOL

_user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
]
_user32.TrackPopupMenu.restype = wintypes.BOOL

_user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
_user32.RegisterHotKey.restype = wintypes.BOOL

_user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.UnregisterHotKey.restype = wintypes.BOOL

_shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
_shell32.Shell_NotifyIconW.restype = wintypes.BOOL

WM_RESTORE_EXISTING: int = _user32.RegisterWindowMessageW("RK98RGBStudio_RestoreWindow")


# ============================================================================
# SINGLE-INSTANCE GUARD
# ============================================================================

class SingleInstanceGuard:
    """Đảm bảo chỉ chạy 1 bản RK98 RGB Studio duy nhất; mở lần 2 sẽ bật cửa sổ đang chạy lên."""

    def __init__(self, mutex_name: str = "Local\\RK98RGBStudio_SingleInstance_Mutex") -> None:
        self._mutex_name = mutex_name
        self._handle: Optional[int] = None
        self.already_running: bool = False

    def acquire(self) -> bool:
        handle = _kernel32.CreateMutexW(None, False, self._mutex_name)
        err = ctypes.get_last_error()
        if handle and err == ERROR_ALREADY_EXISTS:
            _kernel32.CloseHandle(handle)
            self.already_running = True
            return False
        self._handle = handle
        self.already_running = False
        return True

    def notify_existing(self, window_title: str = "RK98 RGB Studio — Desktop Controller") -> None:
        if WM_RESTORE_EXISTING:
            _user32.PostMessageW(HWND_BROADCAST, WM_RESTORE_EXISTING, 0, 0)
        hwnd = _user32.FindWindowW(None, window_title)
        if hwnd:
            _user32.ShowWindow(hwnd, SW_RESTORE)
            _user32.SetForegroundWindow(hwnd)

    def release(self) -> None:
        if self._handle:
            _kernel32.CloseHandle(self._handle)
            self._handle = None


# ============================================================================
# WIN32 SYSTEM TRAY & GLOBAL HOTKEYS
# ============================================================================

class WindowsTrayAndHotkeys:
    """
    Quản lý System Tray Icon (Win32 Shell_NotifyIconW) với Menu đa tầng & Tooltip động,
    cùng Global Hotkeys trên luồng riêng.
    """

    def __init__(
        self,
        ico_path: str,
        get_menu_state: Callable[[], Tuple[List[str], str, bool, str, int]],
        on_open: Callable[[], None],
        on_select_profile: Callable[[str], None],
        on_select_smart_mode: Callable[[str], None],
        on_set_brightness: Callable[[int], None],
        on_toggle_led: Callable[[], None],
        on_reconnect: Callable[[], None],
        on_exit: Callable[[], None],
        on_hotkey_profile: Callable[[int], None],
        hotkeys_enabled: bool = True,
    ) -> None:
        self.ico_path = ico_path
        self.get_menu_state = get_menu_state
        self.on_open = on_open
        self.on_select_profile = on_select_profile
        self.on_select_smart_mode = on_select_smart_mode
        self.on_set_brightness = on_set_brightness
        self.on_toggle_led = on_toggle_led
        self.on_reconnect = on_reconnect
        self.on_exit = on_exit
        self.on_hotkey_profile = on_hotkey_profile
        self._hotkeys_enabled = hotkeys_enabled

        self._hwnd: Optional[int] = None
        self._hicon: Optional[int] = None
        self._nid: Optional[NOTIFYICONDATAW] = None
        self._thread: Optional[threading.Thread] = None
        self._ready_event = threading.Event()
        self._wndproc_ref = WNDPROC(self._wnd_proc)
        self._class_name = f"RK98TrayClass_{id(self)}"
        self._registered_hotkey_ids: List[int] = []
        self._tip_lock = threading.Lock()
        self._tip_text = "RK RGB Studio — Chuột phải để đổi nhanh Profile"

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        ensure_tray_icon_file(self.ico_path)
        self._ready_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="RK98TrayThread", daemon=True)
        self._thread.start()
        self._ready_event.wait(timeout=2.0)

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def set_hotkeys_enabled(self, enabled: bool) -> None:
        self._hotkeys_enabled = enabled
        if self._hwnd:
            _user32.PostMessageW(self._hwnd, WM_UPDATE_HOTKEYS, 1 if enabled else 0, 0)

    def update_tooltip(self, text: str) -> None:
        clean = (text or "RK98 RGB Studio")[:126]
        with self._tip_lock:
            self._tip_text = clean
        if self._hwnd:
            _user32.PostMessageW(self._hwnd, WM_UPDATE_TIP, 0, 0)

    def _register_hotkeys(self) -> None:
        self._unregister_hotkeys()
        if not self._hwnd:
            return
        if _user32.RegisterHotKey(self._hwnd, 100, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x30):
            self._registered_hotkey_ids.append(100)
        for idx in range(4):
            hk_id = 101 + idx
            if _user32.RegisterHotKey(self._hwnd, hk_id, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x31 + idx):
                self._registered_hotkey_ids.append(hk_id)

    def _unregister_hotkeys(self) -> None:
        if not self._hwnd:
            return
        for hk_id in self._registered_hotkey_ids:
            _user32.UnregisterHotKey(self._hwnd, hk_id)
        self._registered_hotkey_ids.clear()

    def _show_context_menu(self) -> None:
        if not self._hwnd:
            return
        profiles, active_profile, is_connected, active_smart, brightness = self.get_menu_state()
        hmenu = _user32.CreatePopupMenu()
        if not hmenu:
            return

        try:
            conn_header = "● Bàn phím RK Đã kết nối" if is_connected else "○ Bàn phím RK Chưa kết nối"
            _user32.AppendMenuW(hmenu, MF_STRING | MF_GRAYED, 0, conn_header)
            _user32.AppendMenuW(hmenu, MF_STRING, ID_CMD_OPEN, "Mở RK RGB Studio")
            _user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)

            for idx, pname in enumerate(profiles):
                flags = MF_STRING | (MF_CHECKED if pname == active_profile and active_smart == "off" else 0)
                _user32.AppendMenuW(hmenu, flags, ID_CMD_PROFILE_BASE + idx, f"Profile: {pname}")

            _user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)

            # Submenu Hiệu ứng thông minh
            h_smart = _user32.CreatePopupMenu()
            if h_smart:
                for idx, (s_key, s_label) in enumerate(SMART_MENU_ITEMS):
                    s_flags = MF_STRING | (MF_CHECKED if s_key == active_smart else 0)
                    _user32.AppendMenuW(h_smart, s_flags, ID_CMD_SMART_BASE + idx, s_label)
                _user32.AppendMenuW(hmenu, MF_POPUP, h_smart, "Hiệu ứng thông minh")

            # Submenu Độ sáng nhanh
            h_bright = _user32.CreatePopupMenu()
            if h_bright:
                for lvl in range(6):
                    b_label = "Tắt đèn (0%)" if lvl == 0 else f"Mức {lvl} ({lvl * 20}%)"
                    b_flags = MF_STRING | (MF_CHECKED if lvl == brightness else 0)
                    _user32.AppendMenuW(h_bright, b_flags, ID_CMD_BRIGHT_BASE + lvl, b_label)
                _user32.AppendMenuW(hmenu, MF_POPUP, h_bright, "Độ sáng nhanh")

            _user32.AppendMenuW(hmenu, MF_STRING, ID_CMD_TOGGLE_LED, "Bật / Tắt đèn LED (Ctrl+Alt+0)")
            _user32.AppendMenuW(hmenu, MF_STRING, ID_CMD_RECONNECT, "Kết nối lại bàn phím RK" if is_connected else "Kết nối bàn phím RK")
            _user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            _user32.AppendMenuW(hmenu, MF_STRING, ID_CMD_EXIT, "Thoát hoàn toàn")

            pt = POINT()
            _user32.GetCursorPos(ctypes.byref(pt))
            _user32.SetForegroundWindow(self._hwnd)

            cmd = _user32.TrackPopupMenu(
                hmenu,
                TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_NONOTIFY | TPM_RETURNCMD,
                pt.x,
                pt.y,
                0,
                self._hwnd,
                None,
            )
            _user32.PostMessageW(self._hwnd, WM_NULL, 0, 0)

            if cmd == ID_CMD_OPEN:
                self.on_open()
            elif cmd == ID_CMD_TOGGLE_LED:
                self.on_toggle_led()
            elif cmd == ID_CMD_RECONNECT:
                self.on_reconnect()
            elif cmd == ID_CMD_EXIT:
                self.on_exit()
            elif ID_CMD_PROFILE_BASE <= cmd < ID_CMD_SMART_BASE:
                p_idx = cmd - ID_CMD_PROFILE_BASE
                if 0 <= p_idx < len(profiles):
                    self.on_select_profile(profiles[p_idx])
            elif ID_CMD_SMART_BASE <= cmd < ID_CMD_BRIGHT_BASE:
                s_idx = cmd - ID_CMD_SMART_BASE
                if 0 <= s_idx < len(SMART_MENU_ITEMS):
                    self.on_select_smart_mode(SMART_MENU_ITEMS[s_idx][0])
            elif ID_CMD_BRIGHT_BASE <= cmd <= ID_CMD_BRIGHT_BASE + 5:
                self.on_set_brightness(cmd - ID_CMD_BRIGHT_BASE)
        finally:
            _user32.DestroyMenu(hmenu)

    def _wnd_proc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if WM_RESTORE_EXISTING and msg == WM_RESTORE_EXISTING:
            self.on_open()
            return 0

        if msg == WM_TRAYICON:
            if lparam in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self.on_open()
            elif lparam == WM_RBUTTONUP:
                self._show_context_menu()
            return 0

        if msg == WM_HOTKEY:
            if wparam == 100:
                self.on_toggle_led()
            elif 101 <= wparam <= 104:
                self.on_hotkey_profile(wparam - 101)
            return 0

        if msg == WM_UPDATE_HOTKEYS:
            if wparam:
                self._register_hotkeys()
            else:
                self._unregister_hotkeys()
            return 0

        if msg == WM_UPDATE_TIP:
            if self._nid is not None:
                with self._tip_lock:
                    self._nid.szTip = self._tip_text
                self._nid.uFlags = NIF_TIP
                _shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self._nid))
            return 0

        if msg == WM_CLOSE:
            self._unregister_hotkeys()
            if self._nid is not None:
                _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
                self._nid = None
            _user32.DestroyWindow(hwnd)
            return 0

        if msg == WM_DESTROY:
            _user32.PostQuitMessage(0)
            return 0

        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run_loop(self) -> None:
        hinst = _kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = self._class_name

        _user32.RegisterClassExW(ctypes.byref(wc))
        hwnd = _user32.CreateWindowExW(
            0, self._class_name, "RK98TrayWindow", 0, 0, 0, 0, 0, None, None, hinst, None
        )
        self._hwnd = hwnd

        if hwnd:
            self._hicon = _user32.LoadImageW(
                None, self.ico_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE
            )
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = WM_TRAYICON
            nid.hIcon = self._hicon
            with self._tip_lock:
                nid.szTip = self._tip_text
            self._nid = nid
            _shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

            if self._hotkeys_enabled:
                self._register_hotkeys()

        self._ready_event.set()

        msg = MSG()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))

        if self._hicon:
            _user32.DestroyIcon(self._hicon)
            self._hicon = None
        _user32.UnregisterClassW(self._class_name, hinst)
        self._hwnd = None


# ============================================================================
# NHẬN DIỆN CỬA SỔ ĐANG MỞ & THỜI GIAN RẢNH (APP-SYNC & IDLE DIMMING)
# ============================================================================

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND

_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int

_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD

_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = ctypes.c_void_p

_kernel32.QueryFullProcessImageNameW.argtypes = [
    ctypes.c_void_p, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
]
_kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL


def get_foreground_app() -> Tuple[str, str]:
    """Trả về (tên_file_exe, tiêu_đề_cửa_sổ) của ứng dụng đang active trên Windows."""
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return "", ""

    title_buf = ctypes.create_unicode_buffer(256)
    _user32.GetWindowTextW(hwnd, title_buf, 256)
    title = title_buf.value.strip()

    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    exe_name = ""
    if pid.value:
        hproc = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if hproc:
            try:
                path_buf = ctypes.create_unicode_buffer(512)
                size = wintypes.DWORD(512)
                if _kernel32.QueryFullProcessImageNameW(hproc, 0, path_buf, ctypes.byref(size)):
                    exe_name = os.path.basename(path_buf.value)
            finally:
                _kernel32.CloseHandle(hproc)

    return exe_name, title


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


_user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
_user32.GetLastInputInfo.restype = wintypes.BOOL

_kernel32.GetTickCount64.argtypes = []
_kernel32.GetTickCount64.restype = ctypes.c_uint64


def get_idle_seconds() -> float:
    """Trả về số giây người dùng chưa chạm chuột hoặc gõ phím."""
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not _user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    now_ms = _kernel32.GetTickCount64() & 0xFFFFFFFF
    elapsed_ms = (now_ms - lii.dwTime) & 0xFFFFFFFF
    return elapsed_ms / 1000.0


# ============================================================================
# ĐỌC HIỆU NĂNG CPU & RAM (WIN32 API)
# ============================================================================

class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


_kernel32.GetSystemTimes.argtypes = [
    ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME)
]
_kernel32.GetSystemTimes.restype = wintypes.BOOL

_kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
_kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL


def _ft_to_int(ft: FILETIME) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


class SystemMetricsReader:
    """Đo % CPU và % RAM sử dụng thực tế trên Windows."""

    def __init__(self) -> None:
        self._prev_idle = 0
        self._prev_kernel = 0
        self._prev_user = 0
        self._prev_idle, self._prev_kernel, self._prev_user = self._read_raw_times()

    def _read_raw_times(self) -> Tuple[int, int, int]:
        idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
        if not _kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return 0, 0, 0
        return _ft_to_int(idle), _ft_to_int(kernel), _ft_to_int(user)

    def sample(self) -> Tuple[float, float]:
        idle, kernel, user = self._read_raw_times()
        d_idle = idle - self._prev_idle
        d_kernel = kernel - self._prev_kernel
        d_user = user - self._prev_user
        self._prev_idle, self._prev_kernel, self._prev_user = idle, kernel, user

        total = d_kernel + d_user
        cpu_pct = 0.0
        if total > 0:
            busy = max(0, total - d_idle)
            cpu_pct = max(0.0, min(100.0, (busy / total) * 100.0))

        mem = MEMORYSTATUSEX()
        mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        ram_pct = 0.0
        if _kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
            ram_pct = float(mem.dwMemoryLoad)

        return cpu_pct, ram_pct


# ============================================================================
# HIỆU ỨNG LIQUID GLASS WINDOWS (DWMAPI) & ĐỌC THÔNG SỐ GPU (NVML / FALLBACK)
# ============================================================================

def apply_window_liquid_glass(tk_client_hwnd: int) -> None:
    """
    Kích hoạt Dark Mode, bo góc Windows 11, viền kính và Acrylic Backdrop qua dwmapi.dll.
    An toàn trên cả Windows 10 (thuộc tính không hỗ trợ sẽ tự bỏ qua).
    """
    try:
        dwm = ctypes.WinDLL("dwmapi")
        dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long

        get_parent = _user32.GetParent
        get_parent.argtypes = [wintypes.HWND]
        get_parent.restype = wintypes.HWND

        hwnd = get_parent(tk_client_hwnd) or tk_client_hwnd
        attrs = [
            (20, 1),           # DWMWA_USE_IMMERSIVE_DARK_MODE
            (33, 2),           # DWMWA_WINDOW_CORNER_PREFERENCE = DWMWCP_ROUND
            (34, 0x004F3624),  # DWMWA_BORDER_COLOR (BGR: subtle sapphire glass rim)
            (38, 3),           # DWMWA_SYSTEMBACKDROP_TYPE = DWMSBT_TRANSIENTWINDOW (Acrylic)
        ]
        for attr, val in attrs:
            c_val = ctypes.c_int(val)
            dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(c_val), ctypes.sizeof(c_val))
    except Exception:
        pass


class _NvmlUtil(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _NvmlMemory(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    ]


@dataclass
class GpuSnapshot:
    available: bool
    name: str
    gpu_pct: float
    vram_pct: float
    vram_used_mb: int
    vram_total_mb: int
    temp_c: Optional[int]
    backend: str
    power_w: Optional[float] = None
    fan_pct: Optional[int] = None
    clock_mhz: Optional[int] = None


class GpuMetricsReader:
    """Đọc % GPU Load, % VRAM, Nhiệt độ (°C), Công suất (W), Quạt (%) & Xung nhịp qua NVML hoặc nvidia-smi."""

    def __init__(self) -> None:
        self._nvml = None
        self._dev_handle = ctypes.c_void_p()
        self._nvml_ready = False
        self._has_power = False
        self._has_fan = False
        self._has_clock = False
        self._gpu_name = "Chưa nhận diện GPU"
        self._last_smi_ts = 0.0
        self._last_smi_snap: Optional[GpuSnapshot] = None
        self._init_nvml()

    def _init_nvml(self) -> None:
        for dll_name in ("nvml.dll", r"C:\Windows\System32\nvml.dll"):
            try:
                nvml = ctypes.CDLL(dll_name)
                if nvml.nvmlInit_v2() != 0:
                    continue
                cnt = ctypes.c_uint(0)
                if nvml.nvmlDeviceGetCount_v2(ctypes.byref(cnt)) != 0 or cnt.value == 0:
                    nvml.nvmlShutdown()
                    continue
                dev = ctypes.c_void_p()
                if nvml.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev)) != 0 or not dev.value:
                    nvml.nvmlShutdown()
                    continue

                nvml.nvmlDeviceGetName.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint]
                nvml.nvmlDeviceGetName.restype = ctypes.c_int
                nvml.nvmlDeviceGetUtilizationRates.argtypes = [ctypes.c_void_p, ctypes.POINTER(_NvmlUtil)]
                nvml.nvmlDeviceGetUtilizationRates.restype = ctypes.c_int
                nvml.nvmlDeviceGetTemperature.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
                nvml.nvmlDeviceGetTemperature.restype = ctypes.c_int
                nvml.nvmlDeviceGetMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_NvmlMemory)]
                nvml.nvmlDeviceGetMemoryInfo.restype = ctypes.c_int

                if hasattr(nvml, "nvmlDeviceGetPowerUsage"):
                    nvml.nvmlDeviceGetPowerUsage.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
                    nvml.nvmlDeviceGetPowerUsage.restype = ctypes.c_int
                    self._has_power = True
                if hasattr(nvml, "nvmlDeviceGetFanSpeed"):
                    nvml.nvmlDeviceGetFanSpeed.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
                    nvml.nvmlDeviceGetFanSpeed.restype = ctypes.c_int
                    self._has_fan = True
                if hasattr(nvml, "nvmlDeviceGetClockInfo"):
                    nvml.nvmlDeviceGetClockInfo.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
                    nvml.nvmlDeviceGetClockInfo.restype = ctypes.c_int
                    self._has_clock = True

                name_buf = ctypes.create_string_buffer(96)
                if nvml.nvmlDeviceGetName(dev, name_buf, 96) == 0:
                    self._gpu_name = name_buf.value.decode("utf-8", errors="ignore").strip() or "NVIDIA GPU"

                self._nvml = nvml
                self._dev_handle = dev
                self._nvml_ready = True
                return
            except Exception:
                continue

    def sample(self) -> GpuSnapshot:
        if self._nvml_ready and self._nvml is not None and self._dev_handle.value:
            try:
                util = _NvmlUtil()
                mem = _NvmlMemory()
                temp = ctypes.c_uint(0)

                ok_u = self._nvml.nvmlDeviceGetUtilizationRates(self._dev_handle, ctypes.byref(util)) == 0
                ok_m = self._nvml.nvmlDeviceGetMemoryInfo(self._dev_handle, ctypes.byref(mem)) == 0
                ok_t = self._nvml.nvmlDeviceGetTemperature(self._dev_handle, 0, ctypes.byref(temp)) == 0

                power_w: Optional[float] = None
                if self._has_power:
                    mw = ctypes.c_uint(0)
                    if self._nvml.nvmlDeviceGetPowerUsage(self._dev_handle, ctypes.byref(mw)) == 0:
                        power_w = round(mw.value / 1000.0, 1)

                fan_pct: Optional[int] = None
                if self._has_fan:
                    fan = ctypes.c_uint(0)
                    if self._nvml.nvmlDeviceGetFanSpeed(self._dev_handle, ctypes.byref(fan)) == 0:
                        fan_pct = int(fan.value)

                clock_mhz: Optional[int] = None
                if self._has_clock:
                    clk = ctypes.c_uint(0)
                    if self._nvml.nvmlDeviceGetClockInfo(self._dev_handle, 0, ctypes.byref(clk)) == 0:
                        clock_mhz = int(clk.value)

                gpu_pct = float(util.gpu) if ok_u else 0.0
                vram_total_mb = int(mem.total // (1024 * 1024)) if ok_m and mem.total > 0 else 0
                vram_used_mb = int(mem.used // (1024 * 1024)) if ok_m else 0
                vram_pct = (mem.used / mem.total * 100.0) if ok_m and mem.total > 0 else 0.0
                temp_c = int(temp.value) if ok_t else None

                return GpuSnapshot(
                    available=True,
                    name=self._gpu_name,
                    gpu_pct=max(0.0, min(100.0, gpu_pct)),
                    vram_pct=max(0.0, min(100.0, vram_pct)),
                    vram_used_mb=vram_used_mb,
                    vram_total_mb=vram_total_mb,
                    temp_c=temp_c,
                    backend="NVML",
                    power_w=power_w,
                    fan_pct=fan_pct,
                    clock_mhz=clock_mhz,
                )
            except Exception:
                pass

        # Fallback nhẹ qua nvidia-smi nếu có (tối đa mỗi 1.5s để không tốn CPU)
        now = time.monotonic()
        if self._last_smi_snap is not None and (now - self._last_smi_ts) < 1.5:
            return self._last_smi_snap

        smi = shutil.which("nvidia-smi")
        if smi:
            try:
                out = subprocess.check_output(
                    [
                        smi,
                        "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,fan.speed,clocks.current.graphics",
                        "--format=csv,noheader,nounits",
                    ],
                    creationflags=0x08000000,  # CREATE_NO_WINDOW
                    timeout=1.5,
                    text=True,
                ).strip()
                if out:
                    parts = [p.strip() for p in out.splitlines()[0].split(",")]
                    if len(parts) >= 5:
                        used_mb = int(float(parts[2]))
                        tot_mb = max(1, int(float(parts[3])))

                        def _opt_float(idx: int) -> Optional[float]:
                            try:
                                return round(float(parts[idx]), 1)
                            except (IndexError, ValueError):
                                return None

                        def _opt_int(idx: int) -> Optional[int]:
                            try:
                                return int(float(parts[idx]))
                            except (IndexError, ValueError):
                                return None

                        snap = GpuSnapshot(
                            available=True,
                            name=parts[0],
                            gpu_pct=max(0.0, min(100.0, float(parts[1]))),
                            vram_pct=max(0.0, min(100.0, used_mb / tot_mb * 100.0)),
                            vram_used_mb=used_mb,
                            vram_total_mb=tot_mb,
                            temp_c=_opt_int(4),
                            backend="SMI",
                            power_w=_opt_float(5),
                            fan_pct=_opt_int(6),
                            clock_mhz=_opt_int(7),
                        )
                        self._last_smi_ts = now
                        self._last_smi_snap = snap
                        return snap
            except Exception:
                pass

        return GpuSnapshot(
            available=False,
            name="Không tìm thấy NVIDIA NVML / GPU",
            gpu_pct=0.0,
            vram_pct=0.0,
            vram_used_mb=0,
            vram_total_mb=0,
            temp_c=None,
            backend="NONE",
        )

    def close(self) -> None:
        if self._nvml_ready and self._nvml is not None:
            try:
                self._nvml.nvmlShutdown()
            except Exception:
                pass
        self._nvml_ready = False
        self._nvml = None


# ============================================================================
# WINDOWS CORE AUDIO PEAK METER (IAudioMeterInformation COM)
# ============================================================================

class COM_GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_parts(cls, d1: int, d2: int, d3: int, d4_hex: str) -> "COM_GUID":
        raw = bytes.fromhex(d4_hex)
        return cls(d1, d2, d3, (ctypes.c_ubyte * 8)(*raw))


CLSID_MMDeviceEnumerator = COM_GUID.from_parts(0xBCDE0395, 0xE52F, 0x467C, "8E3DC4579291692E")
IID_IMMDeviceEnumerator = COM_GUID.from_parts(0xA95664D2, 0x9614, 0x4F35, "A746DE8DB63617E6")
IID_IAudioMeterInformation = COM_GUID.from_parts(0xC02216F6, 0x8C67, 0x4B5B, "9D00D008E73E0064")

_ole32 = ctypes.WinDLL("ole32", use_last_error=False)
_ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
_ole32.CoInitializeEx.restype = ctypes.c_long
_ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(COM_GUID), ctypes.c_void_p, wintypes.DWORD,
    ctypes.POINTER(COM_GUID), ctypes.POINTER(ctypes.c_void_p),
]
_ole32.CoCreateInstance.restype = ctypes.c_long


def _com_vtable_fn(obj_ptr: ctypes.c_void_p, index: int, restype, *argtypes):
    vtable = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn_type = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return fn_type(vtable[index])


class AudioPeakMeter:
    """
    Đọc mức âm lượng đỉnh (0.0 .. 1.0) đang phát ra loa mặc định của Windows.
    Tự động làm mới Audio Endpoint nếu người dùng đổi giữa Loa và Tai nghe USB/Bluetooth.
    """

    def __init__(self) -> None:
        self._meter: Optional[ctypes.c_void_p] = None
        self._com_init = False
        self._zero_streak_start: Optional[float] = None

    def _ensure_meter(self) -> bool:
        if self._meter is not None:
            return True

        if not self._com_init:
            hr = _ole32.CoInitializeEx(None, 0x0)
            if hr in (0, 1, -2147417850):
                self._com_init = True

        enumerator = ctypes.c_void_p()
        hr = _ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            23,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(enumerator),
        )
        if hr != 0 or not enumerator.value:
            return False

        device = ctypes.c_void_p()
        try:
            get_default = _com_vtable_fn(
                enumerator, 4, ctypes.c_long, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
            )
            hr = get_default(enumerator, 0, 0, ctypes.byref(device))
        finally:
            release_enum = _com_vtable_fn(enumerator, 2, wintypes.ULONG)
            release_enum(enumerator)

        if hr != 0 or not device.value:
            return False

        meter = ctypes.c_void_p()
        try:
            activate = _com_vtable_fn(
                device, 3, ctypes.c_long,
                ctypes.POINTER(COM_GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
            )
            hr = activate(device, ctypes.byref(IID_IAudioMeterInformation), 23, None, ctypes.byref(meter))
        finally:
            release_dev = _com_vtable_fn(device, 2, wintypes.ULONG)
            release_dev(device)

        if hr != 0 or not meter.value:
            return False

        self._meter = meter
        return True

    def get_peak(self) -> float:
        if not self._ensure_meter() or self._meter is None:
            return 0.0
        peak = ctypes.c_float(0.0)
        try:
            fn = _com_vtable_fn(self._meter, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_float))
            hr = fn(self._meter, ctypes.byref(peak))
            if hr != 0:
                self.close()
                return 0.0
            val = max(0.0, min(1.0, float(peak.value)))

            now = time.monotonic()
            if val <= 0.0005:
                if self._zero_streak_start is None:
                    self._zero_streak_start = now
                elif (now - self._zero_streak_start) > 5.0:
                    # Làm mới endpoint phòng trường hợp vừa cắm/chuyển tai nghe mới
                    self._zero_streak_start = now
                    self.close()
            else:
                self._zero_streak_start = None
            return val
        except Exception:
            self.close()
            return 0.0

    def close(self) -> None:
        if self._meter is not None:
            try:
                release_meter = _com_vtable_fn(self._meter, 2, wintypes.ULONG)
                release_meter(self._meter)
            except Exception:
                pass
            self._meter = None


# ============================================================================
# SCREEN AMBILIGHT (ASYNC SAMPLER) & WPM TRACKER & WINDOWS STARTUP
# ============================================================================

def capture_screen_dominant_rgb(saturation_boost: float = 1.35, letterbox_crop: bool = True) -> Tuple[int, int, int]:
    """
    Chụp nhanh màn hình và trích xuất màu RGB chủ đạo (ưu tiên các vùng màu rực
    thay vì bị nền trắng/xám nhạt hoặc viền đen phim 21:9 chi phối).
    """
    shot = ImageGrab.grab()
    if letterbox_crop and shot.height > 100:
        margin_y = int(shot.height * 0.12)
        shot = shot.crop((0, margin_y, shot.width, shot.height - margin_y))
    small = shot.resize((64, 36), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32).reshape(-1, 3)

    max_c = arr.max(axis=1)
    min_c = arr.min(axis=1)
    bright_mask = max_c > 22.0
    valid = arr[bright_mask] if np.any(bright_mask) else arr
    chroma = (max_c[bright_mask] - min_c[bright_mask]) if np.any(bright_mask) else (max_c - min_c)

    weights = 0.25 + (chroma / 255.0) * 1.5
    mean_rgb = np.average(valid, axis=0, weights=weights)

    gray = float(mean_rgb.mean())
    boosted = gray + (mean_rgb - gray) * saturation_boost
    clamped = np.clip(np.round(boosted), 0, 255).astype(int)
    return int(clamped[0]), int(clamped[1]), int(clamped[2])


class AmbilightSampler:
    """Chụp & làm mượt màu màn hình trên luồng nền (EMA smoothing) để UI không bao giờ bị khựng."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._fps: int = 5
        self._sat_boost: float = 1.35
        self._letterbox_crop: bool = True
        self._smooth_rgb: Tuple[float, float, float] = (0.0, 212.0, 255.0)
        self._has_sample: bool = False

    def start(self, fps: int = 5, sat_boost: float = 1.35, letterbox_crop: bool = True) -> None:
        self.update_params(fps, sat_boost, letterbox_crop)
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="RK98AmbilightThread", daemon=True)
        self._thread.start()

    def update_params(self, fps: int, sat_boost: float, letterbox_crop: bool = True) -> None:
        with self._lock:
            self._fps = max(2, min(8, int(fps)))
            self._sat_boost = max(1.0, min(2.0, float(sat_boost)))
            self._letterbox_crop = bool(letterbox_crop)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.2)
        self._thread = None

    def get_latest_rgb(self) -> Tuple[int, int, int]:
        with self._lock:
            r, g, b = self._smooth_rgb
        return int(round(r)), int(round(g)), int(round(b))

    def _run(self) -> None:
        alpha = 0.32
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            with self._lock:
                fps = self._fps
                sat = self._sat_boost
                crop = self._letterbox_crop
            try:
                nr, ng, nb = capture_screen_dominant_rgb(sat, letterbox_crop=crop)
                with self._lock:
                    if not self._has_sample:
                        self._smooth_rgb = (float(nr), float(ng), float(nb))
                        self._has_sample = True
                    else:
                        sr, sg, sb = self._smooth_rgb
                        self._smooth_rgb = (
                            sr + (nr - sr) * alpha,
                            sg + (ng - sg) * alpha,
                            sb + (nb - sb) * alpha,
                        )
            except Exception:
                pass

            elapsed = time.monotonic() - t0
            wait_sec = max(0.05, (1.0 / fps) - elapsed)
            self._stop_event.wait(timeout=wait_sec)


_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short
_user32.GetKeyState.argtypes = [ctypes.c_int]
_user32.GetKeyState.restype = ctypes.c_short


def get_lock_key_states() -> Dict[str, bool]:
    """Đọc trạng thái bật/tắt của CapsLock, NumLock, ScrollLock trên Windows."""
    return {
        "caps": bool(_user32.GetKeyState(0x14) & 1),
        "num": bool(_user32.GetKeyState(0x90) & 1),
        "scroll": bool(_user32.GetKeyState(0x91) & 1),
    }


def create_desktop_shortcut(script_path: str, ico_path: str) -> Tuple[bool, str]:
    """Tạo shortcut 'RK98 RGB Studio' ngoài Desktop để mở 1 chạm."""
    try:
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        lnk_path = os.path.join(desktop, "RK98 RGB Studio.lnk")
        py_dir = os.path.dirname(sys.executable)
        pythonw = os.path.join(py_dir, "pythonw.exe")
        exe = pythonw if os.path.exists(pythonw) else sys.executable
        work_dir = os.path.dirname(os.path.abspath(script_path))
        ensure_tray_icon_file(ico_path)

        ps_cmd = (
            f"$ws = New-Object -ComObject WScript.Shell; "
            f"$sc = $ws.CreateShortcut('{lnk_path}'); "
            f"$sc.TargetPath = '{exe}'; "
            f"$sc.Arguments = '\"{os.path.abspath(script_path)}\"'; "
            f"$sc.WorkingDirectory = '{work_dir}'; "
            f"$sc.IconLocation = '{os.path.abspath(ico_path)}'; "
            f"$sc.Description = 'RK98 RGB Studio Controller'; "
            f"$sc.Save()"
        )
        subprocess.check_call(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
            creationflags=0x08000000,
            timeout=8,
        )
        return True, f"Đã tạo Shortcut ngoài Desktop: {lnk_path}"
    except Exception as exc:
        return False, f"Không thể tạo Shortcut Desktop: {exc}"


class WpmTracker:
    """Theo dõi tốc độ gõ phím (WPM), tốc độ đỉnh (Peak WPM) và tổng phím gõ."""

    def __init__(self) -> None:
        self._vks = [0x20] + list(range(0x30, 0x3A)) + list(range(0x41, 0x5B))
        self._prev_down: Dict[int, bool] = {vk: False for vk in self._vks}
        self._timestamps: Deque[float] = collections.deque()
        self.total_keys: int = 0
        self.peak_wpm: int = 0

    def reset_stats(self) -> None:
        self._timestamps.clear()
        self.total_keys = 0
        self.peak_wpm = 0

    def sample_wpm(self) -> int:
        now = time.monotonic()
        for vk in self._vks:
            down = bool(_user32.GetAsyncKeyState(vk) & 0x8000)
            if down and not self._prev_down[vk]:
                self._timestamps.append(now)
                self.total_keys += 1
            self._prev_down[vk] = down

        cutoff = now - 10.0
        while self._timestamps and self._timestamps[0] < cutoff:
            self._timestamps.popleft()

        wpm = int(round((len(self._timestamps) / 5.0) * 6.0))
        if wpm > self.peak_wpm:
            self.peak_wpm = wpm
        return wpm


STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_REG_NAME = "RK98RGBStudio"


def is_windows_startup_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, STARTUP_REG_NAME)
            return bool(val)
    except OSError:
        return False


def set_windows_startup(enabled: bool, script_path: str) -> Tuple[bool, str]:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                py_dir = os.path.dirname(sys.executable)
                pythonw = os.path.join(py_dir, "pythonw.exe")
                exe = pythonw if os.path.exists(pythonw) else sys.executable
                cmd = f'"{exe}" "{os.path.abspath(script_path)}" --minimized'
                winreg.SetValueEx(key, STARTUP_REG_NAME, 0, winreg.REG_SZ, cmd)
                return True, "Đã bật tự khởi động cùng Windows (thu nhỏ xuống System Tray)."

            try:
                winreg.DeleteValue(key, STARTUP_REG_NAME)
            except FileNotFoundError:
                pass
            return True, "Đã tắt tự khởi động cùng Windows."
    except OSError as exc:
        return False, f"Không thể cập nhật Windows Registry: {exc}"
