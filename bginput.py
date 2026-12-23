"""Background input: act on a window without moving the user's cursor or stealing
their keyboard focus, plus a "borrow" fallback that uses the real cursor briefly
and puts it back.

Routes (see routing.py for the order):
  uia     - UI Automation pattern (Invoke/Toggle/Select) on the element. No input at all.
  message - Win32 input messages posted to the window. Works for most Win32, Chrome
            and Electron windows; ignored by some apps (UWP/XAML surfaces, games,
            things that read the real cursor). Cannot reach elevated windows (UIPI).
  borrow  - real SendInput via inputsim, then the cursor/focus is restored.
"""
from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes

import win32api
import win32con
import win32gui
import win32process

import inputsim
import routing

user32 = ctypes.windll.user32


class RouteFailed(Exception):
    """This route cannot perform the action; the caller should try the next one."""


# Window classes known to ignore posted mouse/keyboard messages: input for these
# arrives through a composition/input-sink layer, not the window's message queue.
MESSAGE_DEAF_CLASSES = frozenset({
    "Windows.UI.Core.CoreWindow",
    "ApplicationFrameInputSinkWindow",
    "ApplicationFrameWindow",
    "Windows.UI.Input.InputSite.WindowClass",
})

# Keys that act on the whole system (or are modifiers) and so must go through
# real input, never a message to one window.
SYSTEM_KEYS = frozenset({
    "win", "winleft", "winright", "apps", "printscreen", "prtsc", "prntscrn", "prtscr",
    "volumeup", "volumedown", "volumemute", "playpause", "nexttrack", "prevtrack", "stop",
    "ctrl", "ctrlleft", "ctrlright", "alt", "altleft", "altright", "shift", "shiftleft",
    "shiftright", "capslock", "numlock", "scrolllock", "sleep",
})

EXTENDED_VKS = frozenset({
    win32con.VK_LEFT, win32con.VK_RIGHT, win32con.VK_UP, win32con.VK_DOWN,
    win32con.VK_HOME, win32con.VK_END, win32con.VK_PRIOR, win32con.VK_NEXT,
    win32con.VK_INSERT, win32con.VK_DELETE, win32con.VK_DIVIDE, win32con.VK_NUMLOCK,
})

# Keys that also produce a character the control expects as WM_CHAR.
KEY_CHARS = {"enter": "\r", "return": "\r", "tab": "\t", "backspace": "\b",
             "esc": "\x1b", "escape": "\x1b", "space": " "}

_own_pid = win32process.GetCurrentProcessId()


# ------------------------------------------------------------------ windows
def window_at(x: int, y: int) -> int:
    hwnd = win32gui.WindowFromPoint((x, y))
    if not hwnd:
        raise RouteFailed("no window at that point")
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    if pid == _own_pid:
        raise RouteFailed("the point is covered by this server's own overlay")
    return hwnd


def top_level(hwnd: int) -> int:
    return user32.GetAncestor(hwnd, 2) or hwnd  # GA_ROOT


def _check_class(hwnd: int) -> None:
    cls = win32gui.GetClassName(hwnd)
    if cls in MESSAGE_DEAF_CLASSES:
        raise RouteFailed(f"{cls} windows ignore posted input")


def _post(hwnd: int, msg: int, wparam: int, lparam: int) -> None:
    try:
        win32gui.PostMessage(hwnd, msg, wparam, lparam)
    except win32gui.error as e:
        # ERROR_ACCESS_DENIED here means UIPI: the target runs elevated.
        raise RouteFailed(f"PostMessage rejected ({e.strerror})") from e


# ---------------------------------------------------------------- UIA route
# uiautomation is imported lazily: it costs ~12 MB even when no UIA call is used.
_uia_module = None
_patterns_cache = None


def _uia():
    global _uia_module
    if _uia_module is None:
        import uiautomation as uia
        _uia_module = uia
    return _uia_module


def _patterns():
    global _patterns_cache
    if _patterns_cache is None:
        uia = _uia()
        _patterns_cache = (
            (uia.PatternId.InvokePattern, "Invoke", lambda p: p.Invoke()),
            (uia.PatternId.TogglePattern, "Toggle", lambda p: p.Toggle()),
            (uia.PatternId.SelectionItemPattern, "Select", lambda p: p.Select()),
        )
    return _patterns_cache


# Text inputs need a real caret click, not an "activate" pattern.
_TEXT_TYPES = frozenset({"EditControl", "DocumentControl"})
UIA_CALL_TIMEOUT = 4.0


def _actionable(ctrl, max_up: int = 2):
    """The element itself or a close ancestor that exposes an activation pattern."""
    node = ctrl
    for _ in range(max_up + 1):
        if node is None:
            break
        if node.ControlTypeName in _TEXT_TYPES:
            return None, None
        # Nameless elements from the legacy Win32/MSAA proxy (e.g. Tk widgets) can
        # report a successful Invoke that does nothing; use real input for them.
        if not (node.Name or "").strip() and node.FrameworkId in ("Win32", ""):
            node = node.GetParentControl()
            continue
        for pid, label, call in _patterns():
            pattern = node.GetPattern(pid)
            if pattern is not None:
                return node, (label, call, pattern)
        node = node.GetParentControl()
    return None, None


def _run_with_timeout(fn) -> bool:
    """Run a UIA call on a worker thread. Invoke on a button that opens a modal
    dialog can block until the dialog closes; that still means it worked."""
    done = threading.Event()
    err: list[BaseException] = []

    def work():
        with _uia().UIAutomationInitializerInThread():
            try:
                fn()
            except BaseException as e:  # reported to the caller below
                err.append(e)
            finally:
                done.set()

    threading.Thread(target=work, daemon=True).start()
    finished = done.wait(UIA_CALL_TIMEOUT)
    if err:
        raise RouteFailed(f"UI Automation call failed: {err[0]}")
    return finished


def uia_activate(ctrl) -> str:
    node, found = _actionable(ctrl)
    if node is None:
        raise RouteFailed("element has no clickable UI Automation pattern")
    label, call, pattern = found
    finished = _run_with_timeout(lambda: call(pattern))
    name = (node.Name or "")[:60]
    return f"{label} on {node.ControlTypeName.replace('Control', '')} {name!r}" + (
        "" if finished else " (app still busy - it probably opened a dialog)")


def uia_click_at(x: int, y: int) -> tuple[str, int]:
    ctrl = _uia().ControlFromPoint(x, y)
    if ctrl is None:
        raise RouteFailed("no UI Automation element at that point")
    if ctrl.ProcessId == _own_pid:
        raise RouteFailed("the point is covered by this server's own overlay")
    hwnd = ctrl.NativeWindowHandle or win32gui.WindowFromPoint((x, y))
    return uia_activate(ctrl), top_level(hwnd)


# ------------------------------------------------------------ message route
def post_mouse_move(x: int, y: int) -> int:
    hwnd = window_at(x, y)
    _check_class(hwnd)
    cx, cy = win32gui.ScreenToClient(hwnd, (x, y))
    _post(hwnd, win32con.WM_MOUSEMOVE, 0, routing.make_lparam(cx, cy))
    return top_level(hwnd)


def post_click(x: int, y: int, button: str, clicks: int) -> int:
    hwnd = window_at(x, y)
    _check_class(hwnd)
    cx, cy = win32gui.ScreenToClient(hwnd, (x, y))
    lp = routing.make_lparam(cx, cy)
    # Hover first: many controls only arm their click handler after a mouse move.
    _post(hwnd, win32con.WM_MOUSEMOVE, 0, lp)
    for name, mk in routing.button_messages(button, clicks):
        _post(hwnd, getattr(win32con, name), getattr(win32con, mk) if mk else 0, lp)
        time.sleep(0.02)
    return top_level(hwnd)


def post_wheel(x: int, y: int, notches: int, horizontal: bool) -> int:
    hwnd = window_at(x, y)
    _check_class(hwnd)
    msg = win32con.WM_MOUSEHWHEEL if horizontal else win32con.WM_MOUSEWHEEL
    # Horizontal wheel is positive to the right; our API says positive = right too.
    _post(hwnd, msg, routing.wheel_wparam(notches * 120), routing.make_lparam(x, y))
    return top_level(hwnd)


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("hwndActive", wintypes.HWND), ("hwndFocus", wintypes.HWND),
                ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
                ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND),
                ("rcCaret", wintypes.RECT)]


def focused_control(hwnd: int) -> int:
    """The control holding keyboard focus inside hwnd's UI thread. Each thread keeps
    its own focus even when its window is in the background."""
    tid, _ = win32process.GetWindowThreadProcessId(hwnd)
    info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
    if user32.GetGUIThreadInfo(tid, ctypes.byref(info)) and info.hwndFocus:
        return info.hwndFocus
    return hwnd


def post_text(hwnd: int, text: str) -> int:
    target = focused_control(hwnd)
    _check_class(target)
    data = text.replace("\r\n", "\n").replace("\n", "\r").encode("utf-16-le")
    units = [int.from_bytes(data[i:i + 2], "little") for i in range(0, len(data), 2)]
    for i, unit in enumerate(units, 1):
        _post(target, win32con.WM_CHAR, unit, 1)
        if i % 200 == 0:
            time.sleep(0.02)  # let the target drain its queue on long text
    return target


def post_key(hwnd: int, key: str) -> int:
    key = key.lower()
    if key in SYSTEM_KEYS:
        raise RouteFailed(f"'{key}' is a system key")
    vk = inputsim.vk_for(key)
    if not vk or vk < 0:
        raise RouteFailed(f"no virtual-key code for '{key}'")
    target = focused_control(hwnd)
    _check_class(target)
    scan = user32.MapVirtualKeyW(vk, 0)
    ext = vk in EXTENDED_VKS
    # No WM_CHAR here: the target's own message loop runs TranslateMessage on the
    # posted WM_KEYDOWN and generates it; sending one too doubles Backspace/Enter.
    _post(target, win32con.WM_KEYDOWN, vk, routing.key_lparam(scan, extended=ext))
    _post(target, win32con.WM_KEYUP, vk, routing.key_lparam(scan, up=True, extended=ext))
    return target


def uia_append_text(x: int, y: int, text: str) -> str:
    """Append text to the editable field at (x, y) through its UI Automation
    ValuePattern. Works on background Chromium pages (fires the page's input
    events) without focus or keystrokes. Appends at the END of the field."""
    uia = _uia()
    ctrl = uia.ControlFromPoint(x, y)
    if ctrl is None or ctrl.ProcessId == _own_pid:
        raise RouteFailed("no editable element at Claude's last click point")
    vp = ctrl.GetPattern(uia.PatternId.ValuePattern)
    if vp is None or vp.IsReadOnly:
        raise RouteFailed(f"{ctrl.ControlTypeName} at the last click point is not an editable field")
    new = (vp.Value or "") + text
    if not _run_with_timeout(lambda: vp.SetValue(new)):
        raise RouteFailed("the field did not accept the value in time")
    return f"{ctrl.ControlTypeName.replace('Control', '')} {(ctrl.Name or '')[:40]!r}"


# ------------------------------------------------------------- borrow route
_borrow_lock = threading.Lock()
USER_BUTTON_WAIT = 1.0


def _wait_for_user_buttons() -> None:
    """Don't yank the cursor out of the user's own drag."""
    deadline = time.time() + USER_BUTTON_WAIT
    while time.time() < deadline and any(
            win32api.GetAsyncKeyState(vk) & 0x8000
            for vk in (win32con.VK_LBUTTON, win32con.VK_RBUTTON, win32con.VK_MBUTTON)):
        time.sleep(0.03)


def borrow(action, focus=None, restore_focus: bool = True) -> None:
    """Run `action` with the real cursor/keyboard, then put the cursor back and,
    if we had to activate a window, give foreground back to the user's window.
    `focus` is a callable that activates the target window, or None."""
    with _borrow_lock:
        _wait_for_user_buttons()
        pos = win32api.GetCursorPos()
        prev_fg = win32gui.GetForegroundWindow()
        try:
            if focus is not None:
                focus()
            action()
        finally:
            win32api.SetCursorPos(pos)
            if restore_focus and focus is not None and prev_fg \
                    and win32gui.IsWindow(prev_fg) and win32gui.GetForegroundWindow() != prev_fg:
                _give_back_focus(prev_fg)


def _give_back_focus(hwnd: int) -> None:
    # Silent activation: an ALT-tap hack makes WinUI apps show access-key badges.
    inputsim.focus_window(hwnd)
