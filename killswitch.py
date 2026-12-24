"""Global WinFrame hotkeys and tray icon controller.

Ctrl+Alt+K pauses/resumes or reopens closed access, Ctrl+Alt+Q closes access
(keeping the MCP server connected), Ctrl+Alt+M toggles microphone input only,
and Ctrl+Alt+S stops an in-flight spoken reply. State itself lives in
``control_state.py``; only one server process owns the hotkeys/tray at a time.
"""
from __future__ import annotations

import ctypes
import os
import threading

import control_state
import paths

OWNER = threading.Event()  # set while this process owns the hotkeys and the tray icon
HOTKEY_ID = 0xC1A0
CLOSE_HOTKEY_ID = 0xC1A1
MIC_HOTKEY_ID = 0xC1A2
INTERRUPT_HOTKEY_ID = 0xC1A3
TRAY_MSG_OFFSET = 20
RETRY_MS = 5000
POLL_MS = 700


def _make_icon(path, rgb: tuple[int, int, int]) -> None:
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((4, 4, 60, 60), fill=rgb + (255,), outline=(255, 255, 255, 255), width=4)
    draw.text((22, 18), "C", fill=(255, 255, 255, 255), font_size=28)
    img.save(path, format="ICO", sizes=[(16, 16), (32, 32), (64, 64)])


def start_controller(state: control_state.ControlState = control_state.STATE,
                     on_change=None) -> threading.Thread:
    """Run the hotkey + tray icon message loop on a daemon thread."""
    thread = threading.Thread(target=_controller_loop, args=(state, on_change),
                              name="killswitch", daemon=True)
    thread.start()
    return thread


def _controller_loop(state: control_state.ControlState, on_change) -> None:
    import win32api
    import win32con
    import win32gui

    mods = win32con.MOD_CONTROL | win32con.MOD_ALT | 0x4000  # 0x4000 = MOD_NOREPEAT
    paths.STATE_DIR.mkdir(parents=True, exist_ok=True)
    icons = {}
    for name, rgb in (("active", (34, 160, 70)), ("paused", (200, 40, 40))):
        icon_path = paths.STATE_DIR / f"tray-{name}.ico"
        if not icon_path.exists():
            _make_icon(icon_path, rgb)
        icons[name] = win32gui.LoadImage(
            0, str(icon_path), win32con.IMAGE_ICON, 0, 0,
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

    def refresh_icon(force: bool = False) -> None:
        if not ctx["owner"]:
            return
        key = state_key()
        if ctx["shown"] == key and not force:
            return
        data = (ctx["hwnd"], 0,
                win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP,
                tray_msg, icons["active" if key == "active" else "paused"], tip(key))
        try:
            win32gui.Shell_NotifyIcon(
                win32gui.NIM_MODIFY if ctx["shown"] is not None else win32gui.NIM_ADD,
                data)
            ctx["shown"] = key
        except win32gui.error:
            ctx["shown"] = None  # explorer restarted; re-add next poll

    def toggle() -> None:
        paused = state.toggle()
        refresh_icon()
        if on_change:
            on_change(paused)

    def close_access() -> None:
        """Latch closed+paused, clear runtime markers and hide the overlay."""
        state.close_access()
        control_state.clear_runtime_files()
        refresh_icon(force=True)
        if on_change:
            try:
                on_change(True)
            except Exception:
                pass

    def try_own() -> bool:
        registered = []
        try:
            for hid, vk in ((HOTKEY_ID, ord("K")), (CLOSE_HOTKEY_ID, ord("Q")),
                            (MIC_HOTKEY_ID, ord("M")),
                            (INTERRUPT_HOTKEY_ID, ord("S"))):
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

    def set_timer(ms: int) -> None:
        ctypes.windll.user32.SetTimer(ctx["hwnd"], 1, ms, None)

    def wndproc(hwnd, msg, wparam, lparam):
        if msg == win32con.WM_HOTKEY:
            if wparam == HOTKEY_ID:
                toggle()
            elif wparam == CLOSE_HOTKEY_ID:
                close_access()
            elif wparam == MIC_HOTKEY_ID:
                control_state.MIC_STATE.toggle()
            elif wparam == INTERRUPT_HOTKEY_ID:
                control_state.request_speech_interrupt()
        elif msg == tray_msg and lparam in (win32con.WM_LBUTTONUP,
                                            win32con.WM_LBUTTONDBLCLK):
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

    window_class = win32gui.WNDCLASS()
    window_class.hInstance = win32api.GetModuleHandle(None)
    window_class.lpszClassName = f"WinFrameKillSwitch{os.getpid()}"
    window_class.lpfnWndProc = wndproc
    win32gui.RegisterClass(window_class)
    ctx["hwnd"] = win32gui.CreateWindow(
        window_class.lpszClassName, "WinFrame kill switch",
        0, 0, 0, 0, 0, 0, 0, window_class.hInstance, None)
    if not try_own():
        set_timer(RETRY_MS)
    win32gui.PumpMessages()
