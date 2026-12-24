"""Visible AI control overlay: monitor edge glow, task HUD card and cursor.

Every visual is rendered with Pillow at high resolution (3x/4x supersampling,
LANCZOS downsampling, true per-pixel alpha) and shown through Win32 layered
windows (WS_EX_LAYERED + UpdateLayeredWindow) that are topmost, never activated
and excluded from screen capture (WDA_EXCLUDEFROMCAPTURE). The edge glow is a
thin luminous frame around every monitor, click-through and never focused. The
HUD is a compact card with Pause / Close-access buttons, draggable with its
position saved. WINFRAME_OVERLAY_CAPTURE=1 disables the capture exclusion for
local visual debugging only.

The Win32 message loop runs on its own daemon thread; other threads only talk
to the cursor through a queue.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import threading
import time
from ctypes import wintypes

# Must run before any window is created; a no-op when the host already did it.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

import control_state
import paths
from overlay_render import (
    CURSOR_H, CURSOR_TIP, CURSOR_W, EDGE_PERIOD_ACTIVE, EDGE_PERIOD_PAUSED,
    EDGE_T, HUD_MAX_TASKS, HUD_W, SHADOW_PAD, _age, _edge_strip_premul,
    _premul_bgra, _render_cursor, _render_hud_image, _voice_hud_line,
)

ORANGE, GREY = "#F97316", "#8A8A8A"
IDLE_HIDE_S = 15.0
GLIDE_STEPS, GLIDE_MS = 8, 14
TICK_MS = 40
WDA_EXCLUDEFROMCAPTURE = 0x11
DEBUG_CAPTURE = os.environ.get("WINFRAME_OVERLAY_CAPTURE") == "1"
HUD_POLL_S = 0.18
HUD_STALE_S = 1800.0
ACTIVE_SHOW_S = 45.0
PAUSED_SHOW_S = 900.0
HUD_PATH = paths.HUD_PATH
HUD_POS_PATH = paths.HUD_POS_PATH
ACTIVITY_PATH = paths.ACTIVITY_PATH
VOICE_PATH = paths.VOICE_STATE_PATH
CURSOR_REQUEST_PATH = paths.CURSOR_REQUEST_PATH

# ============================================================================
# Win32 layered-window plumbing
# ============================================================================
class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 1)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


_MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HANDLE, wintypes.HDC,
    ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE
_user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
_user32.CreateWindowExW.restype = wintypes.HWND
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL
_user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
_user32.SetWindowPos.restype = wintypes.BOOL
_user32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT),
    ctypes.POINTER(wintypes.SIZE), wintypes.HDC, ctypes.POINTER(wintypes.POINT),
    wintypes.DWORD, ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD,
]
_user32.UpdateLayeredWindow.restype = wintypes.BOOL
_user32.GetDC.argtypes = [wintypes.HWND]
_user32.GetDC.restype = wintypes.HDC
_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
_user32.ReleaseDC.restype = ctypes.c_int
_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.restype = wintypes.BOOL
_user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
_user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
_user32.EnumDisplayMonitors.argtypes = [
    wintypes.HDC, ctypes.POINTER(wintypes.RECT), _MONITORENUMPROC, wintypes.LPARAM]
_user32.EnumDisplayMonitors.restype = wintypes.BOOL
_user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MONITORINFO)]
_user32.GetMonitorInfoW.restype = wintypes.BOOL
_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int
_user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
_user32.SetTimer.restype = ctypes.c_size_t
_user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
_user32.KillTimer.restype = wintypes.BOOL
_user32.SetCapture.argtypes = [wintypes.HWND]
_user32.SetCapture.restype = wintypes.HWND
_user32.ReleaseCapture.argtypes = []
_user32.ReleaseCapture.restype = wintypes.BOOL
_gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
_gdi32.CreateCompatibleDC.restype = wintypes.HDC
_gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
_gdi32.CreateDIBSection.restype = wintypes.HBITMAP
_gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
_gdi32.SelectObject.restype = wintypes.HGDIOBJ
_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_gdi32.DeleteObject.restype = wintypes.BOOL
_gdi32.DeleteDC.argtypes = [wintypes.HDC]
_gdi32.DeleteDC.restype = wintypes.BOOL

_WS_POPUP = 0x80000000
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_TOPMOST = 0x00000008
_WS_EX_NOACTIVATE = 0x08000000
_SW_HIDE = 0
_SW_SHOWNOACTIVATE = 4
_HWND_TOPMOST = wintypes.HWND(-1)
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_ULW_ALPHA = 2
_DIB_RGB_COLORS = 0
_AC_SRC_OVER = 0
_AC_SRC_ALPHA = 1
_TIMER_TICK = 1
_TIMER_GLIDE = 2


class _Dib:
    """Top-down 32-bit DIB section bound to a memory DC for UpdateLayeredWindow."""

    def __init__(self, w: int, h: int, screen_dc: int) -> None:
        self.w, self.h = w, h
        self.screen_dc = screen_dc
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        self.bits = ctypes.c_void_p()
        self.memdc = _gdi32.CreateCompatibleDC(screen_dc)
        self.hbitmap = _gdi32.CreateDIBSection(
            screen_dc, ctypes.byref(bmi), _DIB_RGB_COLORS,
            ctypes.byref(self.bits), None, 0)
        if not self.memdc or not self.hbitmap or not self.bits.value:
            self.close()
            raise OSError("CreateDIBSection failed")
        _gdi32.SelectObject(self.memdc, self.hbitmap)

    def push(self, hwnd: int, x: int, y: int, premul: bytes,
             const_alpha: int = 255) -> bool:
        if len(premul) != self.w * self.h * 4:
            raise ValueError("pixel buffer size mismatch")
        ctypes.memmove(self.bits.value, premul, len(premul))
        pt_dst = wintypes.POINT(int(x), int(y))
        size = wintypes.SIZE(self.w, self.h)
        pt_src = wintypes.POINT(0, 0)
        blend = _BLENDFUNCTION(
            _AC_SRC_OVER, 0, max(0, min(255, int(const_alpha))), _AC_SRC_ALPHA)
        return bool(_user32.UpdateLayeredWindow(
            hwnd, self.screen_dc, ctypes.byref(pt_dst), ctypes.byref(size),
            self.memdc, ctypes.byref(pt_src), 0, ctypes.byref(blend), _ULW_ALPHA))

    def close(self) -> None:
        try:
            if getattr(self, "hbitmap", None):
                _gdi32.DeleteObject(self.hbitmap)
            if getattr(self, "memdc", None):
                _gdi32.DeleteDC(self.memdc)
        except Exception:
            pass
        self.hbitmap = None
        self.memdc = None


# ============================================================================
# Monitor edge glow
# ============================================================================
class _EdgeGlow:
    """Per-monitor glow strips: layered, click-through, topmost, capture-excluded."""

    def __init__(self, screen_dc: int, hinstance: int) -> None:
        self._screen_dc = screen_dc
        self._hinstance = hinstance
        self._windows: list[dict] = []
        self._layout: list[tuple[int, int, int, int]] = []
        self._visible = False
        self._paused: bool | None = None
        self._last_alpha = -1

    def _monitors(self) -> list[tuple[int, int, int, int]]:
        found: list[tuple[int, int, int, int]] = []

        @_MONITORENUMPROC
        def _collect(hmon, hdc, lprect, lparam):
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                r = info.rcMonitor
                w, h = r.right - r.left, r.bottom - r.top
                if w > 0 and h > 0:
                    found.append((r.left, r.top, w, h))
            return True

        try:
            _user32.EnumDisplayMonitors(None, None, _collect, 0)
        except Exception:
            found = []
        if not found:
            x = _user32.GetSystemMetrics(76)
            y = _user32.GetSystemMetrics(77)
            w = _user32.GetSystemMetrics(78)
            h = _user32.GetSystemMetrics(79)
            if w > 0 and h > 0:
                found.append((x, y, w, h))
        return found

    def _destroy_windows(self) -> None:
        for win in self._windows:
            try:
                _user32.DestroyWindow(win["hwnd"])
                win["dib"].close()
            except Exception:
                pass
        self._windows = []

    def _rebuild(self, monitors) -> None:
        self._destroy_windows()
        self._layout = list(monitors)
        try:
            for (mx, my, mw, mh) in monitors:
                t = EDGE_T
                if mw <= 2 * t or mh <= 2 * t:
                    continue
                strips = (
                    ("top", mx, my, mw, t),
                    ("bottom", mx, my + mh - t, mw, t),
                    ("left", mx, my, t, mh),
                    ("right", mx + mw - t, my, t, mh),
                )
                for kind, x, y, w, h in strips:
                    ex = (_WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW
                          | _WS_EX_TOPMOST | _WS_EX_NOACTIVATE)
                    hwnd = _user32.CreateWindowExW(
                        ex, "STATIC", "WinFrame edge glow", _WS_POPUP,
                        x, y, w, h, None, None, self._hinstance, None)
                    if not hwnd:
                        continue
                    dib = _Dib(w, h, self._screen_dc)
                    self._windows.append({
                        "hwnd": hwnd, "x": x, "y": y, "w": w, "h": h,
                        "dib": dib,
                        "active": _edge_strip_premul(w, h, kind, False),
                        "paused": _edge_strip_premul(w, h, kind, True),
                        "shown": False, "affinity": False,
                        "profile": None,
                    })
        except Exception:
            self._destroy_windows()

    def _push(self, win: dict, paused: bool, alpha: int) -> None:
        key = "paused" if paused else "active"
        win["dib"].push(win["hwnd"], win["x"], win["y"], win[key], alpha)
        win["profile"] = key

    def _show_windows(self, paused: bool, alpha: int) -> None:
        for win in self._windows:
            self._push(win, paused, alpha)
            hwnd = win["hwnd"]
            _user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
            _user32.SetWindowPos(
                hwnd, _HWND_TOPMOST, win["x"], win["y"], win["w"], win["h"],
                _SWP_NOACTIVATE | _SWP_SHOWWINDOW)
            if not DEBUG_CAPTURE and not win["affinity"]:
                win["affinity"] = bool(_user32.SetWindowDisplayAffinity(
                    hwnd, WDA_EXCLUDEFROMCAPTURE))
            win["shown"] = True

    def hide(self) -> None:
        if self._visible:
            for win in self._windows:
                if win["shown"]:
                    _user32.ShowWindow(win["hwnd"], _SW_HIDE)
                    win["shown"] = False
        self._visible = False

    def update(self, visible: bool, paused: bool, now: float) -> None:
        if not visible:
            self.hide()
            return
        if not self._visible:
            monitors = self._monitors()
            if monitors and monitors != self._layout:
                self._rebuild(monitors)
        if not self._windows:
            return

        period = EDGE_PERIOD_PAUSED if paused else EDGE_PERIOD_ACTIVE
        wave = 0.5 - 0.5 * math.cos(2.0 * math.pi * (now % period) / period)
        scale = (0.50 + 0.22 * wave) if paused else (0.68 + 0.32 * wave)
        alpha = int(round(255 * scale))
        profile_changed = (not self._visible) or paused != self._paused
        if profile_changed:
            self._show_windows(paused, alpha)
            self._visible = True
            self._paused = paused
            self._last_alpha = alpha
            return
        if alpha == self._last_alpha:
            return
        for win in self._windows:
            win["dib"].push(win["hwnd"], win["x"], win["y"],
                            win["paused" if paused else "active"], alpha)
        self._last_alpha = alpha


# ============================================================================
# Cursor arrow image
# ============================================================================
# ============================================================================
# Overlay controller
# ============================================================================
def _read_json(path):
    try:
        stat = path.stat()
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        return stat.st_mtime_ns, data
    except (OSError, ValueError, TypeError):
        return None


def _read_cursor_request():
    """Read a cross-process cursor move written by another MCP server instance."""
    data = _read_json(CURSOR_REQUEST_PATH)
    if data is None:
        return None
    mtime_ns, payload = data
    try:
        return mtime_ns, (int(payload["x"]), int(payload["y"]))
    except (KeyError, TypeError, ValueError):
        return None


class ClaudeCursor:
    def __init__(self, state: control_state.ControlState = control_state.STATE,
                 mic_state: control_state.MicState = control_state.MIC_STATE,
                 rate_state: control_state.RateState = control_state.RATE_STATE):
        self._q: queue.Queue = queue.Queue()
        self._state = state
        self._mic_state = mic_state
        self._rate_state = rate_state
        self.ready = threading.Event()
        self.hwnd = 0
        self.capture_excluded = False

        # HUD state
        self._card_x: int | None = None
        self._card_y: int | None = None
        self._card_h = 0
        self._window_w = 0
        self._window_h = 0
        self._hud_shown = False
        self._hud_want_visible = False
        self._hud_sig = None
        self._hud_dirty = False
        self._hover: str | None = None
        self._press: str | None = None
        self._buttons: list[tuple] = []
        self._dragging = False
        self._drag_off = (0, 0)
        self._last_placed = None
        self._last_poll = 0.0
        self._hud_affinity = False
        self._hud_hwnd = 0

        # cursor state
        self._paused = False
        self._cursor_hwnd = 0
        self._cursor_dib: _Dib | None = None
        self._cursor_imgs: dict[bool, bytes] = {}
        self._cursor_visible = False
        self._cursor_pos = [0, 0]
        self._cursor_last = 0.0
        self._cursor_req_stamp = None
        self._glide_from = (0, 0)
        self._glide_to = (0, 0)
        self._glide_index = 0
        self._gliding = False
        self._dib_hud: _Dib | None = None

        self._screen_dc = 0
        self._hinstance = 0
        self._edge: _EdgeGlow | None = None
        self._win32 = None

        threading.Thread(target=self._run, name="claude-cursor", daemon=True).start()

    # ---- called from any thread
    def move_to(self, x: int, y: int) -> None:
        self._q.put((int(x), int(y)))

    # ---- overlay thread (Win32 message loop) ----
    def _run(self) -> None:
        import win32api
        import win32con
        import win32gui

        self._win32 = (win32api, win32con, win32gui)
        self._hinstance = _kernel32.GetModuleHandleW(None)
        self._screen_dc = _user32.GetDC(None)

        try:
            saved = json.loads(HUD_POS_PATH.read_text(encoding="utf-8"))
            self._card_x = int(saved["x"])
            self._card_y = int(saved["y"])
        except (OSError, ValueError, TypeError, KeyError):
            pass

        try:
            self._edge = _EdgeGlow(self._screen_dc, self._hinstance)
        except Exception:
            self._edge = None

        # ---- click-through cursor window ----
        ex = (_WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW
              | _WS_EX_TOPMOST | _WS_EX_NOACTIVATE)
        self._cursor_hwnd = _user32.CreateWindowExW(
            ex, "STATIC", "WinFrame cursor", _WS_POPUP, 0, 0, CURSOR_W, CURSOR_H,
            None, None, self._hinstance, None)
        if self._cursor_hwnd:
            self._cursor_dib = _Dib(CURSOR_W, CURSOR_H, self._screen_dc)
            for paused_flag in (False, True):
                _img, premul = _render_cursor(paused_flag)
                self._cursor_imgs[paused_flag] = premul
            self._cursor_dib.push(self._cursor_hwnd, 0, 0,
                                  self._cursor_imgs[False], 255)
            if DEBUG_CAPTURE:
                self.capture_excluded = False
            else:
                self.capture_excluded = bool(_user32.SetWindowDisplayAffinity(
                    self._cursor_hwnd, WDA_EXCLUDEFROMCAPTURE))
        self.ready.set()

        # ---- HUD window (custom class so it can receive mouse input) ----
        wc = win32gui.WNDCLASS()
        wc.hInstance = win32api.GetModuleHandle(None)
        wc.lpszClassName = f"WinFrameHud{os.getpid()}"
        wc.lpfnWndProc = self._wndproc
        self._cur_hand = win32gui.LoadCursor(0, win32con.IDC_HAND)
        self._cur_sizeall = win32gui.LoadCursor(0, win32con.IDC_SIZEALL)
        wc.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
        try:
            win32gui.RegisterClass(wc)
        except win32gui.error:
            pass
        ex_hud = _WS_EX_LAYERED | _WS_EX_TOOLWINDOW | _WS_EX_TOPMOST | _WS_EX_NOACTIVATE
        self._hud_hwnd = win32gui.CreateWindowEx(
            ex_hud, wc.lpszClassName, "WinFrame HUD", win32con.WS_POPUP,
            0, 0, 10, 10, 0, 0, wc.hInstance, None)
        _user32.SetTimer(self._hud_hwnd, _TIMER_TICK, TICK_MS, None)
        req = _read_cursor_request()
        self._cursor_req_stamp = req[0] if req is not None else None
        self._tick()
        win32gui.PumpMessages()

    # ---- HUD helpers ----
    def _hit_button(self, cx: int, cy: int) -> str | None:
        for x1, y1, x2, y2, action in self._buttons:
            if x1 <= cx <= x2 and y1 <= cy <= y2:
                return action
        return None

    def _screen_size(self) -> tuple[int, int]:
        return _user32.GetSystemMetrics(0), _user32.GetSystemMetrics(1)

    def _save_hud_pos(self) -> None:
        try:
            HUD_POS_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = HUD_POS_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps({"x": self._card_x, "y": self._card_y}),
                           encoding="utf-8")
            tmp.replace(HUD_POS_PATH)
        except OSError:
            pass

    def _move_hud_window(self) -> None:
        if not self._hud_hwnd or not self._hud_shown:
            return
        wx, wy = self._card_x - SHADOW_PAD, self._card_y - SHADOW_PAD
        key = (wx, wy, self._window_w, self._window_h)
        if key == self._last_placed:
            return
        self._last_placed = key
        _user32.SetWindowPos(
            self._hud_hwnd, _HWND_TOPMOST, wx, wy, self._window_w, self._window_h,
            _SWP_NOACTIVATE | _SWP_SHOWWINDOW)

    def _update_drag_position(self) -> None:
        if not self._dragging or self._card_x is None:
            return
        try:
            cx, cy = self._win32[2].GetCursorPos()
        except Exception:
            return
        sw, sh = self._screen_size()
        nx = max(0, min(max(0, sw - HUD_W), cx - self._drag_off[0]))
        ny = max(0, min(max(0, sh - 40), cy - self._drag_off[1]))
        if (nx, ny) != (self._card_x, self._card_y):
            self._card_x, self._card_y = nx, ny
            self._move_hud_window()

    def _do_action(self, action: str) -> None:
        if action == "pause":
            paused = self._state.toggle()
            self._hud_dirty = True
            if not paused:
                try:
                    import voice_daemon
                    voice_daemon.ensure_daemon()
                except Exception:
                    pass
            return
        if action == "mic":
            self._mic_state.toggle()
            self._hud_dirty = True
            return
        if action == "interrupt":
            control_state.request_speech_interrupt()
            self._hud_dirty = True
            return
        if action == "slower":
            self._rate_state.adjust(-1)
            self._hud_dirty = True
            return
        if action == "faster":
            self._rate_state.adjust(1)
            self._hud_dirty = True
            return
        if action == "close":
            # Hide the panel/glow but keep the MCP server connected: agents can
            # still call it and will be asked for access by the user dialog.
            self._state.close_access()
            control_state.clear_runtime_files()
            self._hide_hud()
            self._hide_cursor()
            if self._edge is not None:
                self._edge.hide()

    def _hide_hud(self) -> None:
        self._hud_want_visible = False
        self._hud_dirty = False
        if self._hud_shown and self._hud_hwnd:
            _user32.ShowWindow(self._hud_hwnd, _SW_HIDE)
        self._hud_shown = False
        self._hud_sig = None
        self._last_placed = None
        self._buttons = []
        self._hover = None
        self._press = None
        self._dragging = False

    def _render_hud(self, hud_mtime, title: str, target: str, tasks: list[str],
                    active: int, extra: int, paused: bool, voice_line: str = "",
                    mic_muted: bool = False, tts_rate: int = 0) -> None:
        sw, sh = self._screen_size()
        if self._card_x is None or self._card_y is None:
            self._card_x = max(8, (sw - HUD_W) // 2)
            self._card_y = 22
        self._card_x = max(0, min(max(0, sw - HUD_W), self._card_x))
        self._card_y = max(0, min(max(0, sh - 40), self._card_y))

        img, buttons, card_h = _render_hud_image(
            title, target, tasks, active, extra, paused, self._hover, self._press,
            voice_line, mic_muted, tts_rate)
        self._buttons = buttons
        self._card_h = card_h
        win_w, win_h = img.size
        premul = _premul_bgra(img)
        if (self._dib_hud is None or self._dib_hud.w != win_w
                or self._dib_hud.h != win_h):
            if self._dib_hud is not None:
                self._dib_hud.close()
            self._dib_hud = _Dib(win_w, win_h, self._screen_dc)
        wx, wy = self._card_x - SHADOW_PAD, self._card_y - SHADOW_PAD
        self._dib_hud.push(self._hud_hwnd, wx, wy, premul, 255)
        self._window_w, self._window_h = win_w, win_h
        _user32.SetWindowPos(
            self._hud_hwnd, _HWND_TOPMOST, wx, wy, win_w, win_h,
            _SWP_NOACTIVATE | _SWP_SHOWWINDOW)
        self._last_placed = (wx, wy, win_w, win_h)
        if not self._hud_shown:
            _user32.ShowWindow(self._hud_hwnd, _SW_SHOWNOACTIVATE)
            if not DEBUG_CAPTURE and not self._hud_affinity:
                self._hud_affinity = bool(_user32.SetWindowDisplayAffinity(
                    self._hud_hwnd, WDA_EXCLUDEFROMCAPTURE))
            self._hud_shown = True
        self._hud_want_visible = True
        self._hud_sig = (hud_mtime, title, target, paused, tuple(tasks), active,
                         extra, voice_line, mic_muted, tts_rate, self._hover, self._press)

    def _poll_hud(self, now: float, paused: bool) -> None:
        if self._state.is_closed():
            self._hide_hud()
            self._hide_cursor()
            if self._edge is not None:
                self._edge.hide()
            return
        self._hud_dirty = False
        entry = _read_json(HUD_PATH)
        activity = _read_json(ACTIVITY_PATH)
        voice_entry = _read_json(VOICE_PATH)
        mic_muted = bool(self._mic_state.is_muted())
        tts_rate = int(self._rate_state.get())
        hud_data = None
        hud_mtime = None
        if entry is not None:
            hud_mtime, data = entry
            if _age(data, now) <= HUD_STALE_S:
                hud_data = data
        act_data = activity[1] if activity is not None else None
        voice_data = voice_entry[1] if voice_entry is not None else None
        voice_line = _voice_hud_line(voice_data, now, paused)

        if hud_data is not None:
            title = str(hud_data.get("title") or "AI работает").strip() or "AI работает"
            tasks = [str(t).strip() for t in (hud_data.get("tasks") or [])
                     if str(t).strip()]
            try:
                active = int(hud_data.get("active", 0))
            except (TypeError, ValueError):
                active = 0
            target = str(hud_data.get("target") or "").strip()
        else:
            title = "AI на паузе" if paused else "AI управляет экраном"
            tasks, active = [], 0
            target = ""
        if not target and act_data is not None:
            target = str(act_data.get("target") or "").strip()

        shown_tasks = tasks[:HUD_MAX_TASKS]
        extra = len(tasks) - len(shown_tasks)
        signature = (hud_mtime, title, target, paused, tuple(shown_tasks),
                     active, extra, voice_line, mic_muted, tts_rate, self._hover,
                     self._press)
        if signature == self._hud_sig and self._hud_shown:
            self._hud_want_visible = True
            return
        self._render_hud(hud_mtime, title, target, shown_tasks, active, extra,
                         paused, voice_line, mic_muted, tts_rate)

    # ---- cursor helpers ----
    def _start_glide(self, target) -> None:
        self._glide_from = (self._cursor_pos[0], self._cursor_pos[1])
        self._glide_to = target
        self._glide_index = 0
        self._gliding = True
        self._cursor_last = time.time()
        if self._cursor_hwnd:
            if not self._cursor_visible:
                _user32.ShowWindow(self._cursor_hwnd, _SW_SHOWNOACTIVATE)
                self._cursor_visible = True
            self._place_cursor(self._glide_from[0], self._glide_from[1])
            _user32.SetTimer(self._hud_hwnd, _TIMER_GLIDE, GLIDE_MS, None)

    def _place_cursor(self, tip_x: int, tip_y: int) -> None:
        _user32.SetWindowPos(
            self._cursor_hwnd, _HWND_TOPMOST,
            int(tip_x) - CURSOR_TIP[0], int(tip_y) - CURSOR_TIP[1],
            CURSOR_W, CURSOR_H, _SWP_NOACTIVATE | _SWP_SHOWWINDOW)

    def _advance_glide(self) -> None:
        if not self._gliding:
            _user32.KillTimer(self._hud_hwnd, _TIMER_GLIDE)
            return
        self._glide_index += 1
        if self._glide_index >= GLIDE_STEPS:
            tx, ty = self._glide_to
            self._gliding = False
            _user32.KillTimer(self._hud_hwnd, _TIMER_GLIDE)
        else:
            f = self._glide_index / GLIDE_STEPS
            tx = round(self._glide_from[0] + (self._glide_to[0] - self._glide_from[0]) * f)
            ty = round(self._glide_from[1] + (self._glide_to[1] - self._glide_from[1]) * f)
        self._cursor_pos[0], self._cursor_pos[1] = int(tx), int(ty)
        self._place_cursor(tx, ty)

    def _apply_cursor_profile(self) -> None:
        if self._cursor_dib and self._cursor_hwnd:
            self._cursor_dib.push(
                self._cursor_hwnd, self._cursor_pos[0] - CURSOR_TIP[0],
                self._cursor_pos[1] - CURSOR_TIP[1],
                self._cursor_imgs[self._paused], 255)
            if self._cursor_visible:
                _user32.SetWindowPos(
                    self._cursor_hwnd, _HWND_TOPMOST,
                    self._cursor_pos[0] - CURSOR_TIP[0],
                    self._cursor_pos[1] - CURSOR_TIP[1],
                    CURSOR_W, CURSOR_H, _SWP_NOACTIVATE | _SWP_SHOWWINDOW)

    def _hide_cursor(self) -> None:
        if self._cursor_visible and self._cursor_hwnd:
            _user32.ShowWindow(self._cursor_hwnd, _SW_HIDE)
        self._cursor_visible = False

    # ---- periodic tick ----
    def _tick(self) -> None:
        now = time.time()

        # drain pending cursor moves
        target = None
        try:
            while True:
                target = self._q.get_nowait()
        except queue.Empty:
            pass
        if target is not None:
            self._start_glide(target)
        req = _read_cursor_request()
        if req is not None and req[0] != self._cursor_req_stamp:
            self._cursor_req_stamp = req[0]
            self._start_glide(req[1])

        if self._dragging:
            # Poll mouse button + cursor without SetCapture: capture in this
            # process would also capture the agent's synthetic real-mouse input.
            if _user32.GetAsyncKeyState(0x01) & 0x8000:
                self._update_drag_position()
            else:
                self._dragging = False
                self._save_hud_pos()
                self._hud_dirty = True

        if (self._cursor_visible
                and not self._gliding
                and now - self._cursor_last > IDLE_HIDE_S):
            self._hide_cursor()

        paused = bool(self._state.is_paused())
        if paused != self._paused:
            self._paused = paused
            self._apply_cursor_profile()
            self._hud_dirty = True

        # hover feedback from the real cursor position (never moved by us)
        if self._hud_shown and self._hud_hwnd:
            hover = None
            if not self._dragging and self._card_x is not None:
                try:
                    cx, cy = self._win32[2].GetCursorPos()
                except Exception:
                    cx, cy = -100000, -100000
                if (self._card_x <= cx < self._card_x + HUD_W
                        and self._card_y <= cy < self._card_y + self._card_h):
                    hover = self._hit_button(cx - self._card_x, cy - self._card_y)
            if hover != self._hover:
                self._hover = hover
                self._hud_dirty = True

        if now - self._last_poll >= HUD_POLL_S or self._hud_dirty:
            self._last_poll = now
            self._poll_hud(now, paused)

        if self._edge is not None:
            try:
                self._edge.update(self._hud_want_visible, paused, now)
            except Exception:
                pass

    # ---- Win32 window procedure for the HUD ----
    def _wndproc(self, hwnd, msg, wparam, lparam):
        win32api, win32con, win32gui = self._win32
        try:
            if msg == win32con.WM_TIMER:
                if wparam == _TIMER_TICK:
                    self._tick()
                elif wparam == _TIMER_GLIDE:
                    self._advance_glide()
                return 0

            if msg == win32con.WM_LBUTTONDOWN:
                x = ctypes.c_short(lparam & 0xFFFF).value - SHADOW_PAD
                y = ctypes.c_short((lparam >> 16) & 0xFFFF).value - SHADOW_PAD
                action = self._hit_button(x, y)
                if action is not None:
                    self._press = action
                    self._hover = action
                    self._drag_off = (0, 0)
                else:
                    self._press = None
                    cx, cy = win32gui.GetCursorPos()
                    self._dragging = True
                    self._drag_off = (
                        cx - (self._card_x or 0), cy - (self._card_y or 0))
                self._hud_dirty = True
                return 0

            if msg == win32con.WM_MOUSEMOVE:
                if self._dragging:
                    self._update_drag_position()
                return 0

            if msg == win32con.WM_LBUTTONUP:
                x = ctypes.c_short(lparam & 0xFFFF).value - SHADOW_PAD
                y = ctypes.c_short((lparam >> 16) & 0xFFFF).value - SHADOW_PAD
                action = self._press
                if action is not None:
                    self._press = None
                    if self._hit_button(x, y) == action:
                        self._do_action(action)
                    self._hud_dirty = True
                if self._dragging:
                    self._dragging = False
                    self._save_hud_pos()
                    self._hud_dirty = True
                return 0

            if msg == win32con.WM_NCHITTEST:
                sx = ctypes.c_short(lparam & 0xFFFF).value
                sy = ctypes.c_short((lparam >> 16) & 0xFFFF).value
                if (self._card_x is not None
                        and self._card_x <= sx < self._card_x + HUD_W
                        and self._card_y <= sy < self._card_y + self._card_h):
                    return win32con.HTCLIENT
                return win32con.HTTRANSPARENT

            if msg == win32con.WM_SETCURSOR:
                if (lparam & 0xFFFF) == win32con.HTCLIENT:
                    win32gui.SetCursor(
                        self._cur_hand if self._hover else self._cur_sizeall)
                    return True
                return False

            if msg == win32con.WM_DESTROY:
                win32gui.PostQuitMessage(0)
                return 0
        except Exception:
            pass
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)
