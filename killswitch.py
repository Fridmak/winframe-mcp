"""Kill switch: a paused/active state shared by every server instance, toggled by the
user with Ctrl+Alt+K or by clicking the tray icon. Ctrl+Alt+Q closes control
access completely: it latches the paused state and exits the server process.

The state lives in a small JSON file so it survives restarts and is seen by all
Claude sessions. One server instance owns the hotkeys and tray icon; the others
retry every few seconds so control passes on if the owner exits.
"""
from __future__ import annotations

import ctypes
import json
import os
import threading
import time
from pathlib import Path

STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "windows-control"
STATE_PATH = STATE_DIR / "control-state.json"
CLOSE_REQUEST_PATH = STATE_DIR / "close.request"


class ControlState:
    def __init__(self, path: Path = STATE_PATH):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._cache: tuple[float, bool] | None = None  # (mtime, paused)

    def is_paused(self) -> bool:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return False
        if self._cache and self._cache[0] == mtime:
            return self._cache[1]
        try:
            paused = bool(json.loads(self.path.read_text(encoding="utf-8"))["paused"])
        except (OSError, ValueError, KeyError, TypeError):
            # An unreadable kill switch must not silently mean "go".
            paused = True
        self._cache = (mtime, paused)
        return paused

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"paused": paused, "changed_at": time.time()}),
                           encoding="utf-8")
            os.replace(tmp, self.path)
            # mtime granularity can hide two writes in the same tick; drop the cache.
            self._cache = None

    def toggle(self) -> bool:
        new = not self.is_paused()
        self.set_paused(new)
        return new


STATE = ControlState()


# ------------------------------------------------------------ hotkey + tray icon
OWNER = threading.Event()  # set while this process owns the hotkeys and the tray icon
HOTKEY_ID = 0xC1A0
CLOSE_HOTKEY_ID = 0xC1A1
TRAY_MSG_OFFSET = 20
RETRY_MS = 5000
POLL_MS = 700


def _make_icon(path: Path, rgb: tuple[int, int, int]) -> None:
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=rgb + (255,), outline=(255, 255, 255, 255), width=4)
    d.text((22, 18), "C", fill=(255, 255, 255, 255), font_size=28)
    img.save(path, format="ICO", sizes=[(16, 16), (32, 32), (64, 64)])


def start_controller(state: ControlState = STATE, on_change=None) -> threading.Thread:
    """Run the hotkey + tray icon message loop on a daemon thread."""
    t = threading.Thread(target=_controller_loop, args=(state, on_change),
                         name="killswitch", daemon=True)
    t.start()
    return t


def _controller_loop(state: ControlState, on_change) -> None:
    import win32api
    import win32con
    import win32gui

    mods = win32con.MOD_CONTROL | win32con.MOD_ALT | 0x4000  # 0x4000 = MOD_NOREPEAT
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    icons = {}
    for name, rgb in (("active", (34, 160, 70)), ("paused", (200, 40, 40))):
        p = STATE_DIR / f"tray-{name}.ico"
        if not p.exists():
            _make_icon(p, rgb)
        icons[name] = win32gui.LoadImage(0, str(p), win32con.IMAGE_ICON, 0, 0,
                                         win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE)

    tray_msg = win32con.WM_USER + TRAY_MSG_OFFSET
    ctx = {"owner": False, "shown": None, "hwnd": None}

    def tip(paused: bool) -> str:
        return ("Claude control: PAUSED (Ctrl+Alt+K resume, Ctrl+Alt+Q close)" if paused
                else "Claude control: ACTIVE (Ctrl+Alt+K pause, Ctrl+Alt+Q close)")

    def refresh_icon(force: bool = False):
        if not ctx["owner"]:
            return
        if CLOSE_REQUEST_PATH.exists():
            try:
                CLOSE_REQUEST_PATH.unlink()
            except OSError:
                pass
            close_access()
            return
        paused = state.is_paused()
        if ctx["shown"] == paused and not force:
            return
        data = (ctx["hwnd"], 0, win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP,
                tray_msg, icons["paused" if paused else "active"], tip(paused))
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY if ctx["shown"] is not None
                                      else win32gui.NIM_ADD, data)
            ctx["shown"] = paused
        except win32gui.error:
            ctx["shown"] = None  # explorer restarted; re-add next poll

    def toggle():
        paused = state.toggle()
        refresh_icon()
        if on_change:
            on_change(paused)

    def close_access():
        """Latch paused, remove the HUD and tray icon, then terminate the server."""
        state.set_paused(True)
        for path in (STATE_DIR / "hud.json", STATE_DIR / "activity.json",
                     CLOSE_REQUEST_PATH):
            try:
                path.unlink()
            except OSError:
                pass
        try:
            if ctx["shown"] is not None:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (ctx["hwnd"], 0))
        except win32gui.error:
            pass
        if on_change:
            try:
                on_change(True)
            except Exception:
                pass
        os._exit(0)

    def try_own():
        registered = []
        try:
            for hid, vk in ((HOTKEY_ID, ord("K")), (CLOSE_HOTKEY_ID, ord("Q"))):
                win32gui.RegisterHotKey(ctx["hwnd"], hid, mods, vk)
                registered.append(hid)
        except win32gui.error:
            for hid in registered:
                try:
                    win32gui.UnregisterHotKey(ctx["hwnd"], hid)
                except win32gui.error:
                    pass
            return False
        ctx["owner"] = True
        OWNER.set()
        set_timer(POLL_MS)
        refresh_icon(force=True)
        return True

    def set_timer(ms: int):
        # Same id replaces the existing timer. pywin32 does not wrap SetTimer.
        ctypes.windll.user32.SetTimer(ctx["hwnd"], 1, ms, None)

    def wndproc(hwnd, msg, wparam, lparam):
        if msg == win32con.WM_HOTKEY:
            if wparam == HOTKEY_ID:
                toggle()
            elif wparam == CLOSE_HOTKEY_ID:
                close_access()
        elif msg == tray_msg and lparam in (win32con.WM_LBUTTONUP, win32con.WM_LBUTTONDBLCLK):
            toggle()
        elif msg == win32con.WM_TIMER:
            if not ctx["owner"]:
                try_own()
            else:
                refresh_icon()
        elif msg == win32con.WM_DESTROY:
            if ctx["shown"] is not None:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (hwnd, 0))
            win32gui.PostQuitMessage(0)
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    wc = win32gui.WNDCLASS()
    wc.hInstance = win32api.GetModuleHandle(None)
    wc.lpszClassName = f"WinCtlKillSwitch{os.getpid()}"
    wc.lpfnWndProc = wndproc
    win32gui.RegisterClass(wc)
    ctx["hwnd"] = win32gui.CreateWindow(wc.lpszClassName, "windows-control kill switch",
                                        0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)
    if not try_own():
        set_timer(RETRY_MS)
    win32gui.PumpMessages()
