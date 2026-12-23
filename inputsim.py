"""Lightweight real mouse/keyboard input for windows-control.

PyAutoGUI's import pulls OpenCV, NumPy and Pillow (~250 MB committed) just to
move the pointer and press keys. This module uses pywin32 directly, keeps the
same small API surface needed by the server, maps keys to canonical US virtual
key codes (so hotkeys work on any keyboard layout) and sends Unicode text via
SendInput without touching the clipboard.
"""
from __future__ import annotations

import ctypes
import string
import time
from ctypes import wintypes
from typing import NamedTuple

import win32api
import win32con
import win32gui
import win32process

_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32
_sw = _user32.GetSystemMetrics(0)
_sh = _user32.GetSystemMetrics(1)
FAILSAFE_POINTS = [(0, 0), (max(0, _sw - 1), 0), (0, max(0, _sh - 1)),
                   (max(0, _sw - 1), max(0, _sh - 1))]

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000

_BUTTONS = {
    "left": (0x0002, 0x0004),
    "right": (0x0008, 0x0010),
    "middle": (0x0020, 0x0040),
}


class FailSafeException(Exception):
    """Raised when the pointer is parked in a screen corner."""


class Point(NamedTuple):
    x: int
    y: int


_NAMED_VK = {
    "backspace": 0x08, "tab": 0x09, "clear": 0x0C, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "shiftleft": 0xA0, "shiftright": 0xA1,
    "ctrl": 0x11, "ctrlleft": 0xA2, "ctrlright": 0xA3,
    "alt": 0x12, "altleft": 0xA4, "altright": 0xA5,
    "pause": 0x13, "capslock": 0x14, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "select": 0x29, "print": 0x2A, "execute": 0x2B,
    "printscreen": 0x2C, "prtsc": 0x2C, "prntscrn": 0x2C, "prtscr": 0x2C,
    "insert": 0x2D, "delete": 0x2E, "del": 0x2E, "help": 0x2F,
    "win": 0x5B, "winleft": 0x5B, "winright": 0x5C, "apps": 0x5D, "sleep": 0x5F,
    "num0": 0x60, "num1": 0x61, "num2": 0x62, "num3": 0x63, "num4": 0x64,
    "num5": 0x65, "num6": 0x66, "num7": 0x67, "num8": 0x68, "num9": 0x69,
    "multiply": 0x6A, "add": 0x6B, "separator": 0x6C, "subtract": 0x6D,
    "decimal": 0x6E, "divide": 0x6F, "numlock": 0x90, "scrolllock": 0x91,
    "browserback": 0xA6, "browserforward": 0xA7, "browserrefresh": 0xA8,
    "browserstop": 0xA9, "browsersearch": 0xAA, "browserfavorites": 0xAB,
    "browserhome": 0xAC, "volumemute": 0xAD, "volumedown": 0xAE, "volumeup": 0xAF,
    "nexttrack": 0xB0, "prevtrack": 0xB1, "stop": 0xB2, "playpause": 0xB3,
    "launchmail": 0xB4, "launchmediaselect": 0xB5, "launchapp1": 0xB6,
    "launchapp2": 0xB7, "semicolon": 0xBA, "equals": 0xBB, "comma": 0xBC,
    "minus": 0xBD, "period": 0xBE, "slash": 0xBF, "backtick": 0xC0, "grave": 0xC0,
    "leftbracket": 0xDB, "backslash": 0xDC, "rightbracket": 0xDD, "quote": 0xDE,
    "play": 0xB3, "next": 0xB0, "previous": 0xB1,
}
for _i in range(1, 25):
    _NAMED_VK[f"f{_i}"] = 0x70 + _i - 1
_KEY_CHARS = set(string.ascii_letters + string.digits + string.punctuation + " ")
KEYBOARD_KEYS = frozenset(_NAMED_VK) | frozenset(_KEY_CHARS)
_EXTENDED_VKS = frozenset({
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E,
    0x5B, 0x5C, 0x5D, 0x6F, 0x90, 0xA3, 0xA5,
})

_us_hkl: int | None = None
_char_cache: dict[str, int] = {}


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


_user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
_user32.SendInput.restype = wintypes.UINT


def _us_layout() -> int:
    global _us_hkl
    if _us_hkl is None:
        try:
            _user32.LoadKeyboardLayoutW.argtypes = [ctypes.c_wchar_p, wintypes.UINT]
            _user32.LoadKeyboardLayoutW.restype = ctypes.c_void_p
            _us_hkl = int(_user32.LoadKeyboardLayoutW("00000409", 1) or 0)
        except Exception:
            _us_hkl = 0
        if not _us_hkl:
            _us_hkl = int(_user32.GetKeyboardLayout(0))
    return _us_hkl


def _char_code(ch: str) -> tuple[int, int] | None:
    """Return (shift_state, vk) for a printable character on the US layout."""
    if ch in _char_cache:
        return _char_cache[ch]
    try:
        _user32.VkKeyScanExW.argtypes = [wintypes.WCHAR, ctypes.c_void_p]
        _user32.VkKeyScanExW.restype = ctypes.c_short
        code = int(_user32.VkKeyScanExW(ch, ctypes.c_void_p(_us_layout())))
    except Exception:
        code = -1
    if code == -1 or code < 0 or code > 0xFFFF:
        return None
    value = (code >> 8, code & 0xFF)
    _char_cache[ch] = value
    return value


def vk_for(key: str) -> int | None:
    key = key.lower()
    if key in _NAMED_VK:
        return _NAMED_VK[key]
    if len(key) == 1:
        if key == " ":
            return 0x20
        found = _char_code(key)
        return found[1] if found else None
    return None


def _failsafe() -> None:
    if tuple(win32api.GetCursorPos()) in FAILSAFE_POINTS:
        raise FailSafeException("pointer is in the fail-safe corner")


def focus_window(hwnd: int) -> bool:
    """Bring hwnd to the foreground without injecting an ALT key tap.

    An ALT tap is the classic SetForegroundWindow permission trick, but WinUI
    apps (Paint, Notepad, Settings) react to it by showing keyboard access-key
    badges for a few seconds. AttachThreadInput + SwitchToThisWindow activate
    the window silently instead.
    """
    if not hwnd or not win32gui.IsWindow(hwnd):
        return False
    if win32gui.GetForegroundWindow() == hwnd:
        return True
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    cur_tid = _kernel32.GetCurrentThreadId()
    fg_tid, _ = win32process.GetWindowThreadProcessId(win32gui.GetForegroundWindow())
    tgt_tid, _ = win32process.GetWindowThreadProcessId(hwnd)
    attached: list[int] = []
    for tid in {fg_tid, tgt_tid}:
        if tid and tid != cur_tid:
            try:
                if _user32.AttachThreadInput(cur_tid, tid, True):
                    attached.append(tid)
            except Exception:
                pass
    try:
        _user32.BringWindowToTop(hwnd)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except win32gui.error:
            pass
        try:
            _user32.SetFocus(hwnd)
        except Exception:
            pass
    finally:
        for tid in attached:
            try:
                _user32.AttachThreadInput(cur_tid, tid, False)
            except Exception:
                pass
    time.sleep(0.08)
    if win32gui.GetForegroundWindow() == hwnd:
        return True
    try:
        _user32.SwitchToThisWindow(hwnd, True)
    except Exception:
        pass
    time.sleep(0.08)
    if win32gui.GetForegroundWindow() == hwnd:
        return True
    # Last resort for stubborn foreground locks. Only this path can briefly
    # show access-key badges in WinUI apps.
    win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
    win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except win32gui.error:
        pass
    time.sleep(0.1)
    return win32gui.GetForegroundWindow() == hwnd


def position() -> Point:
    x, y = win32api.GetCursorPos()
    return Point(int(x), int(y))


def _key_event(vk: int, up: bool = False) -> None:
    scan = _user32.MapVirtualKeyW(vk, 0)
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in _EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    win32api.keybd_event(vk, scan, flags, 0)


def _press_vk(vk: int, hold: float = 0.012) -> None:
    _key_event(vk)
    time.sleep(hold)
    _key_event(vk, True)


def press(key: str, presses: int = 1, interval: float = 0.05) -> None:
    vk = vk_for(key)
    if vk is None:
        raise ValueError(f"unknown key {key!r}")
    for i in range(max(1, presses)):
        _press_vk(vk)
        if i + 1 < presses:
            time.sleep(interval)


def hotkey(*keys: str, interval: float = 0.04) -> None:
    vks = [vk_for(k) for k in keys]
    if any(v is None for v in vks):
        raise ValueError(f"unknown keys {keys!r}")
    down: list[int] = []
    try:
        for vk in vks:
            _key_event(vk)
            down.append(vk)
            time.sleep(interval)
    finally:
        for vk in reversed(down):
            _key_event(vk, True)
            time.sleep(min(interval, 0.02))


def _send_unicode(unit: int, up: bool = False) -> bool:
    inp = _INPUT()
    inp.type = 1  # INPUT_KEYBOARD
    inp.ki = _KEYBDINPUT(wVk=0, wScan=unit & 0xFFFF,
                         dwFlags=KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0),
                         time=0, dwExtraInfo=0)
    return _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)) == 1


def write(text: str, interval: float = 0.008) -> None:
    """Type text with Unicode SendInput (works regardless of keyboard layout)."""
    newline = False
    for ch in text:
        if ch == "\r":
            newline = True
            continue
        if ch == "\n":
            _press_vk(0x0D)
            newline = False
        elif ch == "\t":
            _press_vk(0x09)
            newline = False
        elif ch == "\b":
            _press_vk(0x08)
            newline = False
        else:
            newline = False
            data = ch.encode("utf-16-le")
            for i in range(0, len(data), 2):
                unit = int.from_bytes(data[i:i + 2], "little")
                _send_unicode(unit)
                _send_unicode(unit, up=True)
        time.sleep(interval)
    if newline:
        _press_vk(0x0D)


def moveTo(x: float, y: float, duration: float = 0.0) -> None:
    _failsafe()
    sx, sy = win32api.GetCursorPos()
    tx, ty = int(round(x)), int(round(y))
    if duration <= 0:
        win32api.SetCursorPos((tx, ty))
        return
    steps = max(2, min(30, int(duration / 0.01) or 2))
    for i in range(1, steps + 1):
        f = i / steps
        win32api.SetCursorPos((round(sx + (tx - sx) * f), round(sy + (ty - sy) * f)))
        time.sleep(duration / steps)


def dragTo(x: float, y: float, duration: float = 0.5, button: str = "left",
           hold: float = 0.05) -> None:
    _failsafe()
    if button not in _BUTTONS:
        raise ValueError(f"unknown mouse button {button!r}")
    down, up = _BUTTONS[button]
    sx, sy = win32api.GetCursorPos()
    tx, ty = int(round(x)), int(round(y))
    steps = max(2, min(60, int(duration / 0.01) or 2))
    win32api.mouse_event(down, 0, 0, 0, 0)
    try:
        # Let the app register mouse-down before the first move: Paint/WinUI
        # otherwise turns a quick first drag after switching tools into a dot.
        if hold > 0:
            time.sleep(hold)
        for i in range(1, steps + 1):
            f = i / steps
            win32api.SetCursorPos((round(sx + (tx - sx) * f), round(sy + (ty - sy) * f)))
            time.sleep(duration / steps)
        win32api.SetCursorPos((tx, ty))
        time.sleep(0.02)
    finally:
        win32api.mouse_event(up, 0, 0, 0, 0)


def click(x: float, y: float, clicks: int = 1, interval: float = 0.08,
          button: str = "left") -> None:
    _failsafe()
    if button not in _BUTTONS:
        raise ValueError(f"unknown mouse button {button!r}")
    win32api.SetCursorPos((int(round(x)), int(round(y))))
    down, up = _BUTTONS[button]
    for i in range(max(1, clicks)):
        win32api.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.012)
        win32api.mouse_event(up, 0, 0, 0, 0)
        if i + 1 < clicks:
            time.sleep(interval)


def scroll(delta: int) -> None:
    _failsafe()
    win32api.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(delta), 0)


def hscroll(delta: int) -> None:
    _failsafe()
    win32api.mouse_event(MOUSEEVENTF_HWHEEL, 0, 0, int(delta), 0)
