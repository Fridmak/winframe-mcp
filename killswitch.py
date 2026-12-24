"""Kill switch: a paused/active/closed state shared by every server instance,
toggled by the user with Ctrl+Alt+K or by clicking the tray icon. Ctrl+Alt+Q
closes control access: it latches paused+closed, hides the HUD/glow, and keeps
the MCP server connected so agents can still call it (and get a clear refusal)
until the user reopens access with Ctrl+Alt+K or the tray icon.
Ctrl+Alt+M toggles microphone input independently, without pausing control.
Ctrl+Alt+S stops an in-flight spoken reply immediately.

The state lives in a small JSON file so it survives restarts and is seen by all
agent sessions. One server instance owns the hotkeys and tray icon; the others
retry every few seconds so control passes on if the owner exits.
"""
from __future__ import annotations

import ctypes
import json
import os
import threading
import time
from pathlib import Path

STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "winframe"
STATE_PATH = STATE_DIR / "control-state.json"


class ControlState:
    def __init__(self, path: Path = STATE_PATH):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._cache: tuple[float, bool, bool] | None = None  # (mtime, paused, closed)

    def _read(self) -> tuple[bool, bool]:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return False, False
        if self._cache and self._cache[0] == mtime:
            return self._cache[1], self._cache[2]
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            paused = bool(data["paused"])
            closed = bool(data.get("closed", False))
        except (OSError, ValueError, KeyError, TypeError):
            # An unreadable kill switch must not silently mean "go".
            paused, closed = True, False
        self._cache = (mtime, paused, closed)
        return paused, closed

    def is_paused(self) -> bool:
        return self._read()[0]

    def is_closed(self) -> bool:
        return self._read()[1]

    def set_state(self, paused: bool, closed: bool = False) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"paused": paused, "closed": closed,
                                       "changed_at": time.time()}), encoding="utf-8")
            os.replace(tmp, self.path)
            # mtime granularity can hide two writes in the same tick; drop the cache.
            self._cache = None

    def set_paused(self, paused: bool) -> None:
        self.set_state(paused, False)

    def close_access(self) -> None:
        self.set_state(True, True)

    def reopen(self) -> None:
        self.set_state(False, False)

    def toggle(self) -> bool:
        paused, closed = self._read()
        if closed:
            # Ctrl+Alt+K / tray click on a closed panel reopens access.
            self.set_state(False, False)
            return False
        new = not paused
        self.set_state(new, False)
        return new


STATE = ControlState()
MIC_STATE_PATH = STATE_DIR / "voice-mute.json"
RATE_STATE_PATH = STATE_DIR / "voice-rate.json"
SPEECH_INTERRUPT_PATH = STATE_DIR / "voice-interrupt.json"


def request_speech_interrupt(source: str = "manual") -> None:
    """Ask an in-flight SAPI utterance to stop at its next monitor tick.

    source is "manual" (HUD button / Ctrl+Alt+S) or "barge_in" (user speech
    detected by the background listener).
    """
    try:
        SPEECH_INTERRUPT_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = SPEECH_INTERRUPT_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"at": time.time(), "pid": os.getpid(),
                                   "source": source}), encoding="utf-8")
        os.replace(tmp, SPEECH_INTERRUPT_PATH)
    except OSError:
        pass


class MicState:
    """Persistent microphone-input mute flag shared by servers and the HUD.

    A missing file means the microphone is enabled. An unreadable or corrupt
    file fails safe to muted so an agent cannot capture audio by accident.
    Ctrl+Alt+M and the HUD microphone button toggle it without pausing control.
    """

    def __init__(self, path: Path = MIC_STATE_PATH):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._cache: tuple[float, bool] | None = None

    def _read(self) -> bool:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return False
        if self._cache and self._cache[0] == mtime:
            return self._cache[1]
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            muted = bool(data["muted"])
        except (OSError, ValueError, KeyError, TypeError):
            muted = True
        self._cache = (mtime, muted)
        return muted

    def is_muted(self) -> bool:
        """Return True when microphone input is muted by the user."""
        return self._read()

    def set_muted(self, muted: bool) -> None:
        """Persist the microphone mute flag as either muted or enabled."""
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"muted": bool(muted), "changed_at": time.time()}),
                           encoding="utf-8")
            os.replace(tmp, self.path)
            self._cache = None

    def toggle(self) -> bool:
        """Flip the microphone mute flag and return the new muted state."""
        new = not self._read()
        self.set_muted(new)
        return new


MIC_STATE = MicState()


class RateState:
    """Persistent SAPI speech rate setting shared by the HUD and voice tools.

    The rate is an integer from -10 (slowest) to 10 (fastest), with 0 normal.
    A missing or corrupt file falls back to 0. Toggled only by the user via the
    HUD speed buttons; voice_say/voice_ask use it unless an explicit rate is given.
    """

    def __init__(self, path: Path = RATE_STATE_PATH):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._cache: tuple[float, int] | None = None

    def _read(self) -> int:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return 0
        if self._cache and self._cache[0] == mtime:
            return self._cache[1]
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            rate = max(-10, min(10, int(data["rate"])))
        except (OSError, ValueError, KeyError, TypeError):
            rate = 0
        self._cache = (mtime, rate)
        return rate

    def get(self) -> int:
        """Return the persisted speech rate, 0 when unset or unreadable."""
        return self._read()

    def set(self, rate: int) -> int:
        """Persist a clamped speech rate (-10..10) and return the stored value."""
        value = max(-10, min(10, int(rate)))
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"rate": value, "changed_at": time.time()}),
                           encoding="utf-8")
            os.replace(tmp, self.path)
            self._cache = None
        return value

    def adjust(self, delta: int) -> int:
        """Change the speech rate by delta (clamped) and return the new value."""
        return self.set(self._read() + int(delta))


RATE_STATE = RateState()


def clear_runtime_files() -> None:
    """Remove HUD, activity and voice markers written for an active session."""
    for path in (STATE_DIR / "hud.json", STATE_DIR / "activity.json",
                 STATE_DIR / "voice.json"):
        try:
            path.unlink()
        except OSError:
            pass


# ------------------------------------------------------------ hotkey + tray icon
OWNER = threading.Event()  # set while this process owns the hotkeys and the tray icon
HOTKEY_ID = 0xC1A0
CLOSE_HOTKEY_ID = 0xC1A1
MIC_HOTKEY_ID = 0xC1A2
INTERRUPT_HOTKEY_ID = 0xC1A3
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

    def state_key() -> str:
        if state.is_closed():
            return "closed"
        return "paused" if state.is_paused() else "active"

    def tip(key: str) -> str:
        if key == "closed":
            return "WinFrame control: CLOSED (Ctrl+Alt+K to reopen)"
        if key == "paused":
            return "WinFrame control: PAUSED (Ctrl+Alt+K resume, Ctrl+Alt+Q close)"
        return "WinFrame control: ACTIVE (Ctrl+Alt+K pause, Ctrl+Alt+Q close)"

    def refresh_icon(force: bool = False):
        if not ctx["owner"]:
            return
        key = state_key()
        if ctx["shown"] == key and not force:
            return
        data = (ctx["hwnd"], 0, win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP,
                tray_msg, icons["active" if key == "active" else "paused"], tip(key))
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY if ctx["shown"] is not None
                                      else win32gui.NIM_ADD, data)
            ctx["shown"] = key
        except win32gui.error:
            ctx["shown"] = None  # explorer restarted; re-add next poll

    def toggle():
        paused = state.toggle()
        refresh_icon()
        if on_change:
            on_change(paused)

    def close_access():
        """Latch closed+paused, clear the task/HUD data and hide the overlay.

        The server process stays alive: MCP tools remain callable and answer
        with a refusal until the user reopens access (Ctrl+Alt+K / tray icon).
        """
        state.close_access()
        clear_runtime_files()
        refresh_icon(force=True)
        if on_change:
            try:
                on_change(True)
            except Exception:
                pass

    def toggle_mic():
        MIC_STATE.toggle()

    def try_own():
        registered = []
        try:
            for hid, vk in ((HOTKEY_ID, ord("K")), (CLOSE_HOTKEY_ID, ord("Q")),
                            (MIC_HOTKEY_ID, ord("M")), (INTERRUPT_HOTKEY_ID, ord("S"))):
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
            elif wparam == MIC_HOTKEY_ID:
                toggle_mic()
            elif wparam == INTERRUPT_HOTKEY_ID:
                request_speech_interrupt()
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
    wc.lpszClassName = f"WinFrameKillSwitch{os.getpid()}"
    wc.lpfnWndProc = wndproc
    win32gui.RegisterClass(wc)
    ctx["hwnd"] = win32gui.CreateWindow(wc.lpszClassName, "WinFrame kill switch",
                                        0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)
    if not try_own():
        set_timer(RETRY_MS)
    win32gui.PumpMessages()
