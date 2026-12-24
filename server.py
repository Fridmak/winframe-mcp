"""WinFrame — Windows desktop controller MCP server.

Gives an MCP client (Claude Code) mouse, keyboard, screen-vision, UI Automation,
window and program control over this Windows machine, with two hard rules:

  1. No downloads or installs unless the user approves (privileged_action, which is
     gated by a Claude Code permission prompt).
  2. Don't launch programs the hardware can't afford; reclaim memory only from
     windows Claude itself opened.

Emergency stop: slam the mouse into the TOP-LEFT corner of the screen.
"""
from __future__ import annotations

import ctypes
import io
from ctypes import wintypes
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Literal

# Must run before screenshot/input imports, or coordinates drift on scaled displays.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except (AttributeError, OSError):
    ctypes.windll.user32.SetProcessDPIAware()

import psutil
import pyperclip
import win32api
import win32con
import win32gui
import win32process
from logging.handlers import RotatingFileHandler
from mcp.server.mcpserver import Image, MCPServer
from PIL import Image as PILImage
from PIL import ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bginput  # noqa: E402
import inputsim  # noqa: E402
import killswitch  # noqa: E402
import lifecycle  # noqa: E402
import overlay  # noqa: E402
import resources  # noqa: E402
import routing  # noqa: E402
import safety  # noqa: E402
import voice as voice_io  # noqa: E402

HERE = Path(__file__).resolve().parent
LOG_PATH = HERE / "actions.log"
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(message)s",
    handlers=[RotatingFileHandler(LOG_PATH, maxBytes=256 * 1024, backupCount=2,
                                  encoding="utf-8")],
)
log = logging.getLogger("winframe")

LIMITS = resources.Limits()
SHOT_MAX_WIDTH = int(os.environ.get("WINFRAME_SHOT_MAX_WIDTH", "0") or 0)

# Windows Claude opened: hwnd -> info. Memory reclaim only ever touches these,
# never windows the user opened.
LAUNCHED: dict[int, dict] = {}

# Last screenshot geometry so coords="screenshot" can be mapped back to the screen.
_last_shot = {"left": 0, "top": 0, "scale": 1.0}

# Claude's own "focus": the window it last clicked, focused or launched. Keyboard
# tools act on it, so the user's foreground window and keyboard stay theirs.
_TARGET = {"hwnd": 0}
# Where Claude last clicked: the field the Chromium typing route writes into.
_LAST_CLICK = {"hwnd": 0, "xy": None}

# Single shared overlay owner. Multiple OpenCode workspaces spawn several
# windows_control server processes; only the mutex owner draws the HUD/glow.
CURSOR: object | None = None
_MAIN_STARTED = False
_OVERLAY_MUTEX = None
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
_kernel32.CreateMutexW.restype = ctypes.c_void_p
_kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
_kernel32.CloseHandle.restype = ctypes.c_int


def _try_acquire_overlay_mutex() -> bool:
    global _OVERLAY_MUTEX
    if _OVERLAY_MUTEX is not None:
        return True
    try:
        handle = _kernel32.CreateMutexW(None, 0, "Local\\WinFrameOverlayOwner")
        if not handle:
            return True  # cannot create mutex: keep working as an owner
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            _kernel32.CloseHandle(handle)
            return False
        _OVERLAY_MUTEX = handle
        return True
    except Exception:
        return True


class _CursorProxy:
    """Forward cursor moves to the single overlay-owning server process."""

    def __init__(self) -> None:
        self.ready = threading.Event()
        self.ready.set()
        self.capture_excluded = True

    def move_to(self, x: int, y: int) -> None:
        try:
            path = killswitch.STATE_DIR / "cursor.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"x": int(x), "y": int(y), "updated_at": time.time()}),
                           encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            pass


def _overlay_window_matches(prefix: str, visible_only: bool) -> bool:
    found = False

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def callback(hwnd, _lparam):
        nonlocal found
        try:
            if (not visible_only or win32gui.IsWindowVisible(hwnd)) and \
                    win32gui.GetClassName(hwnd).startswith(prefix):
                found = True
                return False
        except Exception:
            pass
        return True

    try:
        ctypes.windll.user32.EnumWindows(callback, 0)
    except Exception:
        return False
    return found


def _overlay_watchdog() -> None:
    """If the overlay owner process exits, another server process takes over."""
    global CURSOR
    while True:
        time.sleep(2.0)
        if _OVERLAY_MUTEX is not None:
            return
        if _try_acquire_overlay_mutex():
            try:
                CURSOR = overlay.ClaudeCursor()
                _audit("OVERLAY_OWNER_TAKEOVER", pid=os.getpid())
                _ensure_voice_daemon()
            except Exception as exc:
                _audit("OVERLAY_TAKEOVER_FAILED", error=str(exc)[:200])
            return

Mode = Literal["auto", "background", "real"]


def _protected_pids() -> set[int]:
    """This server plus its ancestors (Claude Code, terminal) must never be killed."""
    pids = set()
    try:
        p = psutil.Process(os.getpid())
        while p is not None:
            pids.add(p.pid)
            p = p.parent()
    except psutil.Error:
        pass
    return pids


PROTECTED_PIDS = _protected_pids()

INSTRUCTIONS = """\
These tools control the user's real Windows desktop. Work like a careful human operator:

  * Screenshots are 1:1 with screen pixels by default (max_width=0). If you pass
    max_width to shrink one, either use coords="screenshot" on mouse tools or
    account for the scale printed in the note.
  * For repetitive GUI work (drawing 10-50 shapes, filling forms) use ONE
    `batch` call with a list of {"tool": "...", ...args} items instead of a
    separate call per action; then take one screenshot to verify. batch stops
    on the first error or pause.
  * For verification screenshots prefer screenshot(window=...) or region=[...]
    instead of the full desktop to keep context small. In Paint/canvas apps
    commit a shape (click empty canvas or switch tools) before the next one.

LOOP: look -> act -> verify.
  * Start with `screenshot(grid=True)`. Grid labels are REAL screen coordinates, so
    use them directly with coords="screen" (default).
  * Prefer `ui_find` / `ui_click` (UI Automation, by control name) over pixel guessing.
  * After every meaningful action, take another screenshot to confirm it worked.
  * Use `wait` after launching apps or triggering page loads.

YOUR OWN CURSOR (the user keeps theirs):
  * Input tools default to mode="auto": they act in the background (UI Automation or
    window messages) without moving the user's mouse or taking their keyboard focus,
    and only borrow the real cursor when that is impossible. The result says which
    route ran. If a screenshot shows a background action did nothing, retry the same
    call with mode="real".
  * Keyboard tools type into YOUR target window (the one you last clicked, focused or
    launched), or into `window=` if given, not into whatever the user is using.
  * hotkey and mouse_drag always borrow the real input briefly; use them sparingly.
  * The user can PAUSE you at any time (Ctrl+Alt+K or the tray icon). While paused
    every tool refuses. Stop, tell the user, and wait. Never try to resume yourself.
  * The user can CLOSE access with Ctrl+Alt+Q or the HUD button: the panel/glow hide
    and every tool refuses, but the server stays connected. The next tool call shows
    the user a Yes/No access request dialog; if they approve, access reopens and the
    call runs; if they decline or ignore it, stop and wait. Never try to reopen or
    bypass access yourself.

HARD RULES:
  * NEVER download or install anything without the user's explicit OK in chat.
    Launch/type tools block install/download commands, installer files and
    direct-download URLs. Do NOT get around this by clicking "Download"/"Install"
    buttons in browsers, the Microsoft Store or installers. If the user approves,
    use `privileged_action`: a Yes/No dialog pops up on the user's screen and only THEIR click approves it. Never interact with that dialog yourself.
  * Never close windows with possibly unsaved user work without asking first.
  * `launch_program` checks RAM/CPU first. If it refuses, report it, or call
    `reclaim_memory` (closes only windows Claude opened). Never kill user apps to
    make room without asking.
  * Don't type passwords, payment details or 2FA codes unless the user gives them
    for this exact purpose.
  * The HUD panel is mandatory: every desktop tool refuses while the panel is not
    visible on screen. Never try to hide or bypass it; if a tool reports LOCKED
    because the HUD is missing, stop and tell the user.
  * If a tool reports FAILSAFE, the user hit the emergency stop: stop all actions
    and ask what they want.

FINISHING (free the screen):
  * When your desktop task is finished, or before ending your reply when you will
    not need desktop control again, call `release_control`. It hides the HUD and
    glow, latches access closed+paused and frees the screen. Do not leave the
    panel visible after finishing. Exception: keep control open only while the
    user explicitly wants an ongoing interactive or voice session; once they say
    stop/finish, call release_control. Only the user can reopen access
    (Ctrl+Alt+K, tray icon or the access-request dialog); the server also closes
    control automatically when its last connected MCP session ends.

TASKS PANEL (HUD):
  * Call update_hud(title=..., tasks=[...], active=<index>) when you start a desktop task,
    again after each completed step (active moves to the next task; active >= len(tasks)
    marks all done; active=-1 marks all pending), and update_hud(clear=True) when finished
    or when handing control back.
  * The panel appears automatically whenever you act on the desktop and has Pause
    and Close-access buttons for the user. It also shows Claude's current target
    window; call update_hud after switching windows so that line stays current.
    Keep task texts short (2-6 words) in the user's language. This is the user's
    window into what you do; the panel is always visible while control is active,
    and clear=True only returns it to the compact status view.

VOICE (optional local speech):
  * A local background listener runs while control is active, the HUD is visible
    and microphone input is enabled. It continuously captures the user's speech,
    transcribes it on-device with Hex, and queues each utterance in the shared
    voice inbox even while you are busy or not calling a voice tool.
  * `voice_inbox(timeout_seconds=0, consume=True)` returns queued utterances as
    JSON: {"messages": [{"text": ..., "age_seconds": ..., "said_at": ...}],
    "microphone_muted": bool}. Call `voice_inbox()` at the start of every turn in
    voice mode, between long task steps, and before telling the user you are
    finished; handle queued user speech before continuing. `voice_listen` waits
    for a NEW utterance after the call starts (older queued messages are left for
    voice_inbox; pass include_queued=True only if you intentionally want the
    oldest queued item); `voice_ask` speaks a question then waits for a fresh
    reply; `voice_say` only speaks; `voice_status` reports
    Hex/model/microphone/daemon/inbox diagnostics.
  * Every USER_SAID result includes `TIMING: age_seconds=..., said_at=...` (and
    voice_inbox includes the same fields per message). Check age_seconds: a
    message older than a few seconds is queued speech from earlier, not an
    immediate answer to your last question. Never present stale queued speech as
    a fresh reply; use the timestamps to decide what it responds to.
  * Use voice only when the user asks to talk by voice or the session is already
    a voice conversation. Do not switch ordinary text requests to speech. Keep
    spoken turns to 1-3 short sentences, one question at a time. Use
    `USER_SAID: ...` or inbox text as the user's reply. If listening returns
    `NO_SPEECH:`, ask once more or stop using voice. If it returns
    `VOICE_ABORTED:`, the user paused/closed access or hid the HUD: stop and
    wait. Never speak secrets, passwords, or payment details. If the user says
    to stop talking (for example "стоп", "хватит", "тихо"), acknowledge briefly
    and stop using voice.
  * Voice is local-only: Hex transcribes the microphone on-device and Windows
    SAPI speaks on-device; temporary WAV files are deleted. Voice tools obey the
    same HUD-visible, unpaused, access-open gate as every other tool.
  * The user can mute ONLY the microphone with the HUD microphone button or
    Ctrl+Alt+M without pausing control. That mute is controlled only by the
    user: never try to unmute it yourself. While muted the background listener
    stops, and voice_listen/voice_ask return `MIC_MUTED: ...` when nothing was
    queued. Speech captured before the mute is still transcribed and queued:
    queued messages are returned by voice_inbox and voice_listen even while
    muted. Do not retry listening; continue working or wait for the user.
  * Barge-in: while voice_say/voice_ask is playing, about 2 s of meaningful
    user speech stops playback automatically. voice_ask then waits for and
    returns the interrupting speech as `USER_SAID: ...`; voice_say returns
    `VOICE_INTERRUPTED: ...`, so call voice_inbox/voice_listen to read what the
    user said and respond to it. The user can also stop speech immediately with
    the HUD "Прервать речь" button or Ctrl+Alt+S.
  * The HUD "Медленнее"/"Быстрее" buttons adjust the user's persisted speech
    rate (-10..10, default 0 = normal); the current value is shown on the HUD
    and in voice_status.voice_say/voice_ask use that setting when `rate` is
    omitted; do not override it unless the user explicitly asks to speak faster
    or slower for this call.
"""

mcp = MCPServer("winframe", instructions=INSTRUCTIONS, version="1.0.0")


# --------------------------------------------------------------------- helpers
def _audit(event: str, **details) -> None:
    log.info("%s %s", event, json.dumps(details, default=str, ensure_ascii=False))


def _touch_activity() -> None:
    """Write the HUD heartbeat so the user sees a status panel while we work."""
    try:
        target_title = ""
        h = _TARGET.get("hwnd")
        if h and win32gui.IsWindow(h):
            try:
                target_title = win32gui.GetWindowText(h)[:120]
            except win32gui.error:
                pass
        path = killswitch.STATE_DIR / "activity.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"updated_at": time.time(), "target": target_title}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


_confirm_pending = threading.Event()


def _ask_user(title: str, text: str, timeout_s: int = 120) -> bool:
    """Native top-most Yes/No dialog, default No, auto-No on timeout.

    This deliberately does NOT rely on Claude Code permission prompts, which are
    skipped in bypass-permissions mode. While it is open every input tool refuses
    to run, so the model cannot click 'Yes' for itself.
    """
    flags = (win32con.MB_YESNO | win32con.MB_ICONWARNING | win32con.MB_DEFBUTTON2
             | win32con.MB_SYSTEMMODAL | win32con.MB_SETFOREGROUND | win32con.MB_TOPMOST)
    _confirm_pending.set()
    try:
        # MessageBoxTimeoutW is exported by user32 but undocumented; returns 32000 on timeout.
        rc = ctypes.windll.user32.MessageBoxTimeoutW(
            None, text, title, flags, 0, timeout_s * 1000)
    finally:
        _confirm_pending.clear()
    approved = rc == win32con.IDYES
    _audit("USER_DECISION", title=title, approved=approved, rc=rc)
    return approved


PAUSED_MSG = ("PAUSED by the user (kill switch, Ctrl+Alt+K / tray icon). Every tool is "
              "disabled. Stop, tell the user you are paused, and wait for them to resume. "
              "Do not try to resume control yourself.")
HUD_LOCKED_MSG = ("LOCKED: the status panel (HUD) is not visible on screen. Desktop tools "
                  "are disabled until the panel is shown. Do not try to work around it; "
                  "ask the user to press Ctrl+Alt+K to reopen access.")
ACCESS_DENIED_MSG = ("ACCESS DENIED: the user declined or did not answer the access request. "
                     "Access stays closed; do not retry automatically. Stop and wait for the user.")
FAILSAFE_MSG = ("FAILSAFE: the user moved the mouse to the top-left corner (emergency stop). "
                "Stop all actions now and ask the user how to proceed.")

_access_request_lock = threading.Lock()


def _request_access(tool: str) -> bool:
    """Ask the user (topmost Yes/No dialog, default No) to reopen closed access."""
    if not killswitch.STATE.is_closed():
        return True
    if not _access_request_lock.acquire(blocking=False):
        return False  # another access request is already pending
    try:
        if not killswitch.STATE.is_closed():
            return True
        if _confirm_pending.is_set():
            return False
        approved = _ask_user(
            "WinFrame MCP - запрос доступа",
            "Агент просит доступ к управлению компьютером.\n\n"
            f"Инструмент: {tool}\n\n"
            "Разрешить? Да - открыть плашку и выполнить действие; "
            "Нет - оставить доступ закрытым.",
            timeout_s=90,
        )
        if not approved:
            _audit("ACCESS_DENIED", tool=tool)
            return False
        killswitch.STATE.reopen()
        _audit("ACCESS_GRANTED", tool=tool)
        _wait_hud_visible(2.0)
        _ensure_voice_daemon()
        return True
    finally:
        _access_request_lock.release()


def _hud_visible() -> bool:
    """True when ANY server instance shows the shared WinFrameHud window."""
    return _overlay_window_matches("WinFrameHud", visible_only=True)


def _wait_hud_visible(timeout: float = 1.5) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if _hud_visible():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.025)


def _ensure_voice_daemon() -> None:
    try:
        voice_io.ensure_daemon()
    except Exception:
        pass


def _voice_stop_reason() -> str | None:
    """Why an in-flight voice action must stop now, or None while it may continue."""
    if killswitch.STATE.is_closed():
        return "access closed by the user"
    if killswitch.STATE.is_paused():
        return "paused by the user"
    if _confirm_pending.is_set():
        return "a permission dialog is open"
    if _MAIN_STARTED and not _hud_visible():
        return "the HUD is not visible"
    return None


def _blocked_reason(tool: str) -> str | None:
    if killswitch.STATE.is_paused():
        _audit("PAUSED_REFUSAL", tool=tool)
        return PAUSED_MSG
    if _confirm_pending.is_set():
        return ("LOCKED: a permission dialog is waiting for the USER. Input tools "
                "are disabled until they answer it. Do not try to answer it yourself.")
    # Checked explicitly because background actions never touch the pointer, while
    # the real-input helpers would raise only after the tool already started.
    if tuple(win32api.GetCursorPos()) in inputsim.FAILSAFE_POINTS:
        _audit("FAILSAFE", tool=tool)
        return FAILSAFE_MSG
    return None


def _guard(fn, as_list: bool = False):
    """Every tool except control_status goes through this: refuse while paused or
    while a permission dialog is open, and turn real-input fail-safe
    exceptions into a clear instruction to halt."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if _MAIN_STARTED and fn.__name__ != "control_status" and killswitch.STATE.is_closed():
            if not _request_access(fn.__name__):
                _audit("ACCESS_REFUSAL", tool=fn.__name__)
                return [ACCESS_DENIED_MSG] if as_list else ACCESS_DENIED_MSG
        if (reason := _blocked_reason(fn.__name__)):
            return [reason] if as_list else reason
        if _MAIN_STARTED and fn.__name__ != "control_status" and not _wait_hud_visible():
            _audit("HUD_LOCKED", tool=fn.__name__)
            return [HUD_LOCKED_MSG] if as_list else HUD_LOCKED_MSG
        try:
            result = fn(*args, **kwargs)
        except inputsim.FailSafeException:
            _audit("FAILSAFE", tool=fn.__name__)
            return [FAILSAFE_MSG] if as_list else FAILSAFE_MSG
        except (ValueError, LookupError) as exc:
            # Bad window names/keys/coordinates: tell the agent what to fix instead
            # of failing with an opaque MCP "unexpected tool error".
            _audit("TOOL_ERROR", tool=fn.__name__, error=str(exc)[:200])
            return [f"error: {exc}"] if as_list else f"error: {exc}"
        except Exception as exc:  # never leak a raw MCP "unexpected tool error"
            _audit("TOOL_ERROR", tool=fn.__name__,
                   error=f"{type(exc).__name__}: {exc}"[:240])
            msg = f"error: {type(exc).__name__}: {exc}"
            return [msg] if as_list else msg
        if fn.__name__ not in ("update_hud", "control_status"):
            _touch_activity()
        return result
    return wrapper


_failsafe_guard = _guard


def _set_target(hwnd: int) -> None:
    if hwnd and win32gui.IsWindow(hwnd):
        _TARGET["hwnd"] = bginput.top_level(hwnd)


def _target_hwnd(window: str | None) -> int:
    """window= wins; else Claude's target window; else the foreground window."""
    if window:
        hwnd = _find_window(window)["hwnd"]
        _set_target(hwnd)
        return hwnd
    h = _TARGET["hwnd"]
    if h and win32gui.IsWindow(h):
        return h
    return win32gui.GetForegroundWindow()


def _show_cursor(x: int, y: int) -> None:
    if CURSOR is not None:
        CURSOR.move_to(x, y)


def _focuser(hwnd: int):
    """Callable for bginput.borrow that activates hwnd only if it isn't already."""
    if not hwnd or win32gui.GetForegroundWindow() == hwnd:
        return None
    return lambda: _focus(hwnd)


BORROWED = "real cursor (borrowed briefly, then put back)"
VERIFY_HINT = ("; background messages give no confirmation, so check with a screenshot "
               "and retry with mode=\"real\" if nothing happened")


def _virtual_bounds() -> tuple[int, int, int, int]:
    left = win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
    top = win32api.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
    w = win32api.GetSystemMetrics(win32con.SM_CXVIRTUALSCREEN)
    h = win32api.GetSystemMetrics(win32con.SM_CYVIRTUALSCREEN)
    return left, top, left + w, top + h


def _to_screen(x: int, y: int, coords: str) -> tuple[int, int]:
    if coords == "screenshot":
        s = _last_shot
        x, y = round(s["left"] + x * s["scale"]), round(s["top"] + y * s["scale"])
    l, t, r, b = _virtual_bounds()
    if not (l <= x < r and t <= y < b):
        raise ValueError(f"({x},{y}) is off-screen; desktop spans x {l}..{r - 1}, y {t}..{b - 1}")
    return x, y


def _is_cloaked(hwnd: int) -> bool:
    cloaked = ctypes.c_int(0)
    ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return cloaked.value != 0


def _proc_name(pid: int) -> str:
    try:
        return psutil.Process(pid).name()
    except psutil.Error:
        return "?"


def _top_windows() -> list[dict]:
    fg = win32gui.GetForegroundWindow()
    out = []

    def cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd) or _is_cloaked(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd)
        if not title or win32gui.GetWindow(hwnd, win32con.GW_OWNER):
            return True
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        out.append({
            "hwnd": hwnd,
            "title": title,
            "process": _proc_name(pid),
            "pid": pid,
            "state": "minimized" if win32gui.IsIconic(hwnd)
            else "maximized" if ctypes.windll.user32.IsZoomed(hwnd) else "normal",
            "rect": [l, t, r - l, b - t],
            "foreground": hwnd == fg,
            "opened_by_claude": hwnd in LAUNCHED,
        })
        return True

    win32gui.EnumWindows(cb, None)
    return out


def _find_window(window: str) -> dict:
    """Resolve a window by hwnd (digits) or case-insensitive title/process substring."""
    wins = _top_windows()
    if window.strip().isdigit():
        hwnd = int(window)
        for w in wins:
            if w["hwnd"] == hwnd:
                return w
        raise ValueError(f"no visible window with hwnd {hwnd}")
    needle = window.lower()
    matches = [w for w in wins if needle in w["title"].lower()] or \
              [w for w in wins if needle in w["process"].lower()]
    if not matches:
        raise ValueError(f"no window matching '{window}'. Use list_windows to see what's open.")
    matches.sort(key=lambda w: (not w["foreground"], w["state"] == "minimized"))
    return matches[0]


def _focus(hwnd: int) -> bool:
    return inputsim.focus_window(hwnd)


def _monitor_box(monitor: str) -> tuple[int, int, int, int]:
    """'all' = every monitor; '1','2',... = that monitor; 'active' = the monitor
    holding Claude's target window, else the foreground window (falls back to the
    pointer's monitor)."""
    import mss
    with mss.mss() as sct:
        mons = sct.monitors
    if monitor == "all":
        m = mons[0]
    elif monitor.isdigit() and 1 <= int(monitor) < len(mons):
        m = mons[int(monitor)]
    else:
        fg = _TARGET["hwnd"] if win32gui.IsWindow(_TARGET["hwnd"]) else 0
        fg = fg or win32gui.GetForegroundWindow()
        if fg and not win32gui.IsIconic(fg):
            l, t, r, b = win32gui.GetWindowRect(fg)
            px, py = (l + r) // 2, (t + b) // 2
        else:
            px, py = inputsim.position()
        m = next((m for m in mons[1:] if m["left"] <= px < m["left"] + m["width"]
                  and m["top"] <= py < m["top"] + m["height"]), mons[1])
    return m["left"], m["top"], m["width"], m["height"]


def _grab(region: tuple[int, int, int, int] | None) -> tuple[PILImage.Image, int, int]:
    import mss
    with mss.mss() as sct:
        if region is None:
            region = _monitor_box("active")
        left, top, w, h = region
        raw = sct.grab({"left": left, "top": top, "width": w, "height": h})
        return PILImage.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX"), left, top


def _draw_grid(img: PILImage.Image, left: int, top: int, step: int = 100) -> None:
    draw = ImageDraw.Draw(img)
    w, h = img.size
    start_x = step - (left % step) if left % step else 0
    start_y = step - (top % step) if top % step else 0
    for x in range(start_x, w, step):
        major = (left + x) % (step * 5) == 0
        draw.line([(x, 0), (x, h)], fill=(255, 0, 0) if major else (255, 120, 120), width=1)
        draw.text((x + 2, 2), str(left + x), fill=(255, 255, 0))
    for y in range(start_y, h, step):
        major = (top + y) % (step * 5) == 0
        draw.line([(0, y), (w, y)], fill=(255, 0, 0) if major else (255, 120, 120), width=1)
        draw.text((2, y + 2), str(top + y), fill=(255, 255, 0))


def _encode(img: PILImage.Image, left: int, top: int, max_width: int) -> tuple[Image, str]:
    scale = 1.0
    if max_width > 0 and img.width > max_width:
        scale = img.width / max_width
        img = img.resize((max_width, round(img.height / scale)), PILImage.LANCZOS)
    _last_shot.update(left=left, top=top, scale=scale)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70)
    note = (f"Screenshot {img.width}x{img.height} of screen region starting at ({left},{top}); "
            + ("1 image px = 1 screen px (native, no scaling)." if scale == 1.0
               else f"1 image px = {scale:.3f} screen px; pass coords=\"screenshot\" to click tools "
                    "or pass max_width=0 for native 1:1."))
    return Image(data=buf.getvalue(), format="jpeg"), note


def _ensure_safe_text(text: str, action: str) -> str | None:
    verdict = safety.check_command(text)
    if not verdict.allowed:
        _audit("BLOCKED", action=action, text=text, reason=verdict.reason)
        return safety.denial_message(action, verdict)
    return None


# ----------------------------------------------------------------------- mouse
def _click(sx: int, sy: int, button: str, clicks: int, mode: str,
           window_hwnd: int = 0) -> str:
    """Try each route in order; return a description of the one that worked."""
    _LAST_CLICK.update(hwnd=bginput.top_level(win32gui.WindowFromPoint((sx, sy))), xy=(sx, sy))
    errors = []
    for route in routing.click_routes(mode, button, clicks):
        try:
            if route == "uia":
                what, hwnd = bginput.uia_click_at(sx, sy)
                _set_target(hwnd)
                return f"UI Automation ({what}); your cursor was not moved"
            if route == "message":
                _set_target(bginput.post_click(sx, sy, button, clicks))
                return "background window messages" + VERIFY_HINT
            focus = _focuser(window_hwnd) if window_hwnd else None
            bginput.borrow(lambda: inputsim.click(sx, sy, clicks=clicks, interval=0.08,
                                                  button=button), focus=focus)
            _set_target(win32gui.WindowFromPoint((sx, sy)))
            return BORROWED
        except bginput.RouteFailed as e:
            errors.append(f"{route}: {e}")
    raise bginput.RouteFailed("; ".join(errors))


@mcp.tool()
@_failsafe_guard
def mouse_click(
    x: int,
    y: int,
    button: Literal["left", "right", "middle"] = "left",
    clicks: int = 1,
    coords: Literal["screen", "screenshot"] = "screen",
    mode: Mode = "auto",
    window: str | None = None,
) -> str:
    """Click at (x, y). clicks=2 for double-click. coords="screenshot" maps pixel
    positions from the last (possibly downscaled) screenshot back to the screen.
    mode: "auto" (background first, borrow the real cursor only if needed),
    "background" (never touch the real cursor), "real" (use the real cursor).
    window= activates that window for the real-cursor click and restores focus."""
    sx, sy = _to_screen(x, y, coords)
    hwnd = _target_hwnd(window) if window else (
        _TARGET["hwnd"] if win32gui.IsWindow(_TARGET["hwnd"]) else 0)
    try:
        route = _click(sx, sy, button, clicks, mode, hwnd)
    except bginput.RouteFailed as e:
        return f"could not click at ({sx},{sy}): {e}"
    _show_cursor(sx, sy)
    _audit("click", x=sx, y=sy, button=button, clicks=clicks, route=route.split(" (")[0])
    return f"{button} x{clicks} click at ({sx},{sy}) via {route}"


@mcp.tool()
@_failsafe_guard
def mouse_move(x: int, y: int, duration: float = 0.2,
               coords: Literal["screen", "screenshot"] = "screen",
               mode: Mode = "auto") -> str:
    """Move Claude's pointer (e.g. to hover and reveal tooltips/menus). In the
    background this sends a hover to the window under the point; mode="real"
    moves the real cursor and leaves it there."""
    sx, sy = _to_screen(x, y, coords)
    _show_cursor(sx, sy)
    if mode != "real":
        try:
            _set_target(bginput.post_mouse_move(sx, sy))
            return f"Claude's pointer at ({sx},{sy}); hover sent in the background"
        except bginput.RouteFailed as e:
            if mode == "background":
                return f"could not hover at ({sx},{sy}) in the background: {e}"
    inputsim.moveTo(sx, sy, duration=duration)
    return f"real pointer moved to ({sx},{sy})"


@mcp.tool()
@_failsafe_guard
def mouse_drag(x1: int, y1: int, x2: int, y2: int,
               button: Literal["left", "right", "middle"] = "left",
               duration: float = 0.5,
               coords: Literal["screen", "screenshot"] = "screen",
               window: str | None = None) -> str:
    """Press at (x1,y1), drag to (x2,y2), release. For sliders, selecting text,
    moving files/icons, resizing panes and drawing in Paint. Always uses the real
    cursor (apps track drags through it), activates Claude's target window (or
    `window=`) for the drag if it is not in front, then puts the cursor and
    foreground focus back."""
    a = _to_screen(x1, y1, coords)
    b = _to_screen(x2, y2, coords)

    def drag():
        if focus is not None:
            # Activating a background window can swallow the first mouse-down;
            # give the activation a moment to settle before pressing.
            time.sleep(0.12)
        inputsim.moveTo(*a)
        time.sleep(0.05)
        inputsim.dragTo(*b, duration=duration, button=button)

    hwnd = _target_hwnd(window) if window else (
        _TARGET["hwnd"] if win32gui.IsWindow(_TARGET["hwnd"]) else 0)
    focus = _focuser(hwnd) if hwnd else None
    bginput.borrow(drag, focus=focus)
    _show_cursor(*b)
    _audit("drag", start=a, end=b, window=focus is not None)
    return f"dragged {a} -> {b} via {BORROWED}"


@mcp.tool()
@_failsafe_guard
def mouse_scroll(amount: int, x: int | None = None, y: int | None = None,
                 horizontal: bool = False,
                 coords: Literal["screen", "screenshot"] = "screen",
                 mode: Mode = "auto") -> str:
    """Scroll by `amount` wheel notches (positive = up/right, negative = down/left)
    at (x, y), so the right pane receives it. Without x,y it scrolls the centre of
    Claude's target window."""
    if x is not None and y is not None:
        sx, sy = _to_screen(x, y, coords)
    else:
        l, t, r, b = win32gui.GetWindowRect(_target_hwnd(None))
        sx, sy = (l + r) // 2, (t + b) // 2
    kind = "horizontally " if horizontal else ""
    _show_cursor(sx, sy)
    if mode != "real":
        try:
            # Our API says positive = up/right; for vertical wheel that is a positive
            # delta, but WM_MOUSEHWHEEL is positive to the right as well.
            _set_target(bginput.post_wheel(sx, sy, amount, horizontal))
            return f"scrolled {kind}{amount} notches at ({sx},{sy}) via background message"
        except bginput.RouteFailed as e:
            if mode == "background":
                return f"could not scroll at ({sx},{sy}) in the background: {e}"

    def wheel():
        inputsim.moveTo(sx, sy)
        (inputsim.hscroll if horizontal else inputsim.scroll)(amount * 120)

    bginput.borrow(wheel, restore_focus=False)
    return f"scrolled {kind}{amount} notches at ({sx},{sy}) via {BORROWED}"


@mcp.tool()
@_failsafe_guard
def mouse_position() -> str:
    """Current pointer position plus screen size."""
    p = inputsim.position()
    l, t, r, b = _virtual_bounds()
    import mss
    with mss.mss() as sct:
        mons = [f"monitor {i}: x {m['left']}..{m['left'] + m['width'] - 1}, "
                f"y {m['top']}..{m['top'] + m['height'] - 1}" for i, m in enumerate(sct.monitors[1:], 1)]
    return f"pointer ({p.x},{p.y}); desktop x {l}..{r - 1}, y {t}..{b - 1}\n" + "\n".join(mons)


# -------------------------------------------------------------------- keyboard
def _real_type(text: str) -> None:
    if text.isascii():
        inputsim.write(text, interval=0.008)
        return
    try:
        saved = pyperclip.paste()
    except pyperclip.PyperclipException:
        saved = None
    pyperclip.copy(text)
    inputsim.hotkey("ctrl", "v")
    time.sleep(0.1)
    if saved is not None:
        pyperclip.copy(saved)


def _title(hwnd: int) -> str:
    try:
        return win32gui.GetWindowText(hwnd)[:60]
    except win32gui.error:
        return "?"


@mcp.tool()
@_failsafe_guard
def type_text(text: str, press_enter: bool = False, window: str | None = None,
              mode: Mode = "auto") -> str:
    """Type text into Claude's target window (the one last clicked/focused/launched),
    or into `window` (title/process/hwnd). Click the field first so it has the caret.
    Any Unicode works. In the background the user's keyboard focus is untouched.
    Download/install commands are blocked."""
    if (blocked := _ensure_safe_text(text, "type_text")):
        return blocked
    hwnd = _target_hwnd(window)
    chromium = routing.is_chromium(win32gui.GetClassName(hwnd))
    errors = []
    for route in routing.key_routes(mode, chromium=chromium):
        try:
            if route == "uia_value":
                if _LAST_CLICK["hwnd"] != hwnd or not _LAST_CLICK["xy"]:
                    raise bginput.RouteFailed("click the text field first so Claude knows which one")
                what = bginput.uia_append_text(*_LAST_CLICK["xy"], text)
                how = f"UI Automation value of {what}, appended at the END of the field"
                if press_enter:
                    bginput.borrow(lambda: inputsim.press("enter"), focus=_focuser(hwnd))
                    how += "; Enter pressed with the real keyboard (focus borrowed, given back)"
            elif route == "message":
                bginput.post_text(hwnd, text)
                if press_enter:
                    bginput.post_key(hwnd, "enter")
                how = "background messages" + VERIFY_HINT
            else:
                def act():
                    _real_type(text)
                    if press_enter:
                        inputsim.press("enter")
                bginput.borrow(act, focus=_focuser(hwnd))
                how = "real keyboard (focus borrowed, then given back)"
            _audit("type", chars=len(text), enter=press_enter, route=route, window=_title(hwnd))
            return (f"typed {len(text)} chars" + (" + Enter" if press_enter else "")
                    + f" into {_title(hwnd)!r} via {how}")
        except bginput.RouteFailed as e:
            errors.append(f"{route}: {e}")
    return f"could not type into {_title(hwnd)!r}: " + "; ".join(errors)


@mcp.tool()
@_failsafe_guard
def press_key(key: str, presses: int = 1, window: str | None = None,
              mode: Mode = "auto") -> str:
    """Press a single key in Claude's target window (or `window`): enter, esc, tab,
    backspace, delete, up/down/left/right, home, end, pageup, pagedown, f1..f12,
    space. System keys (win, printscreen, volume...) always use the real keyboard."""
    k = key.lower()
    if k not in inputsim.KEYBOARD_KEYS:
        return f"unknown key '{key}'. Valid examples: enter, esc, tab, f5, win, volumemute"
    system = k in bginput.SYSTEM_KEYS
    hwnd = 0 if system else _target_hwnd(window)
    chromium = bool(hwnd) and routing.is_chromium(win32gui.GetClassName(hwnd))
    routes = ["borrow"] if system else routing.key_routes(mode, chromium=chromium, text=False)
    if not routes:
        return (f"cannot press {key} in {_title(hwnd)!r} with mode=\"background\": Chromium "
                "windows ignore background key presses. Use mode=\"auto\" or \"real\".")
    errors = []
    for route in routes:
        try:
            if route == "message":
                for _ in range(presses):
                    bginput.post_key(hwnd, k)
                    time.sleep(0.03)
                how = "background messages" + VERIFY_HINT
            else:
                bginput.borrow(lambda: inputsim.press(k, presses=presses, interval=0.05),
                               focus=None if system else _focuser(hwnd))
                how = "real keyboard"
            where = "" if system else f" in {_title(hwnd)!r}"
            return f"pressed {key} x{presses}{where} via {how}"
        except bginput.RouteFailed as e:
            errors.append(f"{route}: {e}")
    return f"could not press {key}: " + "; ".join(errors)


@mcp.tool()
@_failsafe_guard
def hotkey(keys: list[str], window: str | None = None) -> str:
    """Press a key combination, e.g. ["ctrl","c"], ["alt","tab"], ["win","d"],
    ["ctrl","shift","esc"], ["win","shift","s"]. Apps read the real modifier state,
    so this always uses the real keyboard: Claude's target window (or `window`) is
    focused for an instant, then focus is given back. Combos with "win" are global
    and focus nothing."""
    bad = [k for k in keys if k.lower() not in inputsim.KEYBOARD_KEYS]
    if bad:
        return f"unknown keys {bad}"
    lowered = [k.lower() for k in keys]
    is_global = any(k in ("win", "winleft", "winright") for k in lowered)
    hwnd = 0 if is_global else _target_hwnd(window)
    bginput.borrow(lambda: inputsim.hotkey(*lowered, interval=0.04),
                   focus=None if is_global else _focuser(hwnd))
    _audit("hotkey", keys=keys, window=_title(hwnd) if hwnd else None)
    return "pressed " + "+".join(keys) + ("" if is_global else f" in {_title(hwnd)!r}")


# ---------------------------------------------------------------------- vision
@mcp.tool(structured_output=False)
@(lambda fn: _guard(fn, as_list=True))
def screenshot(
    window: str | None = None,
    region: list[int] | None = None,
    monitor: str = "active",
    grid: bool = True,
    max_width: int = SHOT_MAX_WIDTH,
) -> list:
    """See the screen. Default: the monitor holding the active window, at native
    1:1 resolution (1 image px = 1 screen px). Or monitor="1"/"2"/"all", one
    window (title/hwnd), or region [left, top, width, height] to zoom in on
    small text. Pass max_width>0 to shrink (then use coords="screenshot" on
    mouse tools). grid=True overlays a 100px grid labelled in REAL screen
    coordinates, so you can click those numbers directly."""
    box = _monitor_box(monitor)
    if window:
        w = _find_window(window)
        if w["state"] == "minimized":
            _focus(w["hwnd"])
            w = _find_window(str(w["hwnd"]))
        box = tuple(w["rect"])
    elif region:
        box = tuple(region)
    img, left, top = _grab(box)
    if grid:
        _draw_grid(img, left, top)
    image, note = _encode(img, left, top, max_width)
    p = inputsim.position()
    return [note + f" Pointer at ({p.x},{p.y}).", image]


_FIND_SCRIPT = r"""
import ctypes, json, sys
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass
import cv2
import numpy as np
from PIL import ImageGrab

tpl = cv2.imread(sys.argv[1], cv2.IMREAD_COLOR)
if tpl is None:
    print(json.dumps({"error": "cannot read image"}))
    raise SystemExit(0)
left, top, w, h = map(int, sys.argv[2:6])
img = ImageGrab.grab(bbox=(left, top, left + w, top + h), all_screens=True)
hay = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
if hay.shape[0] < tpl.shape[0] or hay.shape[1] < tpl.shape[1]:
    print(json.dumps({"error": "template is larger than the active monitor"}))
    raise SystemExit(0)
res = cv2.matchTemplate(hay, tpl, cv2.TM_CCOEFF_NORMED)
_, score, _, loc = cv2.minMaxLoc(res)
print(json.dumps({"score": float(score), "loc": [int(loc[0]), int(loc[1])],
                  "tw": int(tpl.shape[1]), "th": int(tpl.shape[0])}))
"""


@mcp.tool()
@_guard
def find_on_screen(template_path: str, confidence: float = 0.85) -> str:
    """Locate an image (e.g. a saved icon/button crop) on screen with OpenCV
    template matching. Returns the centre in screen coordinates for mouse_click.
    Matching runs in a short-lived helper so OpenCV/NumPy never stay in the
    server's memory."""
    left, top, width, height = _monitor_box("active")
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _FIND_SCRIPT, template_path,
             str(left), str(top), str(width), str(height)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, env={**os.environ, "PYTHONUTF8": "1"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"template search failed: {exc}"
    data = None
    for line in reversed(proc.stdout.splitlines()):
        try:
            data = json.loads(line)
            break
        except ValueError:
            continue
    if not isinstance(data, dict):
        tail = (proc.stderr or "").strip().splitlines()
        return f"template search failed: {tail[-1] if tail else 'no output'}"
    if data.get("error"):
        if data["error"] == "cannot read image":
            return f"cannot read image {template_path}"
        return str(data["error"])
    score = float(data["score"])
    if score < confidence:
        return f"not found (best match {score:.2f} < {confidence})"
    loc = data["loc"]
    cx = left + int(loc[0]) + int(data["tw"]) // 2
    cy = top + int(loc[1]) + int(data["th"]) // 2
    return f"found at ({cx},{cy}) confidence {score:.2f}"


@mcp.tool()
@_guard
def pixel_color(x: int, y: int) -> str:
    """RGB colour at a screen point (check toggles, status lights, loading states)."""
    img, _, _ = _grab((x, y, 1, 1))
    r, g, b = img.getpixel((0, 0))
    return f"({x},{y}) = rgb({r},{g},{b}) #{r:02x}{g:02x}{b:02x}"


# --------------------------------------------------------------- UI Automation
def _uia_root(window: str | None):
    # Tool calls run on worker threads; UI Automation needs COM on each thread.
    # uiautomation is imported lazily so idle servers keep a small footprint.
    import pythoncom
    import uiautomation as uia
    pythoncom.CoInitialize()
    if window:
        return uia.ControlFromHandle(_find_window(window)["hwnd"])
    return uia.GetForegroundControl().GetTopLevelControl()


INSTALL_BUTTON = re.compile(
    r"^\s*(download|install|get|update|upgrade|add to (chrome|edge|firefox)|run installer)\b"
    r"|\b(download|install)\s+(now|anyway|update)\b",
    re.IGNORECASE,
)

INTERACTIVE = frozenset({
    "Button", "Edit", "CheckBox", "RadioButton", "ComboBox", "MenuItem", "Hyperlink",
    "ListItem", "TabItem", "TreeItem", "SplitButton", "Slider", "Spinner", "DataItem",
    "Document", "MenuBar", "ToolBar",
})


def _walk(ctrl, depth: int, max_depth: int, out: list, limit: int, name_filter: str | None):
    if len(out) >= limit or depth > max_depth:
        return
    for child in ctrl.GetChildren():
        if len(out) >= limit:
            return
        try:
            rect = child.BoundingRectangle
            name = child.Name or ""
            ctype = child.ControlTypeName.replace("Control", "")
            # Nameless panes/groups are layout scaffolding, not something to click.
            useful = bool(name.strip()) or ctype in INTERACTIVE
            if useful and rect.width() > 0 and rect.height() > 0 and not child.IsOffscreen:
                if not name_filter or name_filter in name.lower() or \
                        name_filter in (child.AutomationId or "").lower():
                    out.append({
                        "type": ctype,
                        "name": name[:80],
                        "id": child.AutomationId,
                        "center": [rect.xcenter(), rect.ycenter()],
                        "enabled": child.IsEnabled,
                        "ctrl": child,  # for ui_click's UI Automation route; not printed
                    })
        except Exception:  # elements can vanish mid-walk; skip them
            continue
        _walk(child, depth + 1, max_depth, out, limit, name_filter)


@mcp.tool()
@_guard
def ui_find(window: str | None = None, name_contains: str | None = None,
            max_depth: int = 12, limit: int = 80) -> str:
    """List visible UI elements (buttons, fields, menus, links, tabs, list items)
    in a window via Windows UI Automation, with their click centres. Default:
    the foreground window. Filter with name_contains. Far more reliable than
    pixel-guessing for standard Windows/Office/browser UIs."""
    root = _uia_root(window)
    out: list = []
    _walk(root, 0, max_depth, out, limit, name_contains.lower() if name_contains else None)
    header = f"Window: {root.Name!r} — {len(out)} elements"
    lines = [f"{e['type']:<12} {e['name']!r:<45} id={e['id']!r} center={e['center']}"
             + ("" if e["enabled"] else " (disabled)") for e in out]
    return header + "\n" + "\n".join(lines)


@mcp.tool()
@_failsafe_guard
def ui_click(name: str, window: str | None = None,
             control_type: str | None = None, double: bool = False,
             mode: Mode = "auto") -> str:
    """Click a UI element by its visible name (exact match first, then substring),
    e.g. ui_click("Save"), ui_click("File", control_type="MenuItem"). Presses it
    through UI Automation when possible, so no cursor moves at all."""
    if (blocked := _ensure_safe_text(name, "ui_click")):
        return blocked
    if INSTALL_BUTTON.search(name):
        return safety.denial_message(
            f"ui_click('{name}')", safety.Verdict(False, "that button downloads or installs software"))
    root = _uia_root(window)
    found: list = []
    _walk(root, 0, 15, found, 400, name.lower())
    if control_type:
        found = [e for e in found if e["type"].lower() == control_type.lower()]
    if not found:
        return f"no element named '{name}' in {root.Name!r}. Try ui_find to list them."
    exact = [e for e in found if e["name"].lower() == name.lower()]
    target = (exact or found)[0]
    if INSTALL_BUTTON.search(target["name"]):
        return safety.denial_message(
            f"ui_click('{target['name']}')",
            safety.Verdict(False, "that button downloads or installs software"))
    x, y = target["center"]
    _set_target(root.NativeWindowHandle)
    _LAST_CLICK.update(hwnd=bginput.top_level(root.NativeWindowHandle), xy=(x, y))
    route = None
    if mode != "real" and not double:
        try:
            route = "UI Automation (" + bginput.uia_activate(target["ctrl"]) + \
                    "); your cursor was not moved"
        except bginput.RouteFailed:
            route = None
    if route is None:
        try:
            route = _click(x, y, "left", 2 if double else 1, mode)
        except bginput.RouteFailed as e:
            return f"found {target['type']} {target['name']!r} at ({x},{y}) but could not click it: {e}"
    _show_cursor(x, y)
    _audit("ui_click", name=target["name"], type=target["type"], at=(x, y), route=route.split(" (")[0])
    return f"clicked {target['type']} {target['name']!r} at ({x},{y}) via {route}"


# --------------------------------------------------------------------- windows
@mcp.tool()
@_guard
def list_windows() -> str:
    """All visible top-level windows: hwnd, title, process, pid, state,
    rect=[left, top, width, height] in screen pixels, foreground, opened_by_claude."""
    wins = _top_windows()
    return json.dumps(wins, indent=1, ensure_ascii=False)


@mcp.tool()
@_failsafe_guard
def focus_window(window: str, activate: bool = False) -> str:
    """Make a window Claude's target (keyboard tools then type into it) and raise
    it, restoring it if minimised, WITHOUT taking the user's keyboard focus.
    activate=True also makes it the real foreground window (steals focus).
    Accepts title substring, process name, or hwnd."""
    w = _find_window(window)
    hwnd = w["hwnd"]
    _set_target(hwnd)
    if activate:
        ok = _focus(hwnd)
        return f"{'focused' if ok else 'tried to focus (Windows may have blocked it)'}: {w['title']!r}"
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
    win32gui.SetWindowPos(hwnd, win32con.HWND_TOP, 0, 0, 0, 0,
                          win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    _show_cursor((l + r) // 2, (t + b) // 2)
    return f"target is now {w['title']!r} (raised; your keyboard focus was not taken)"


@mcp.tool()
@_failsafe_guard
def window_action(
    window: str,
    action: Literal["minimize", "maximize", "restore", "close", "move", "resize", "snap_left", "snap_right"],
    x: int | None = None, y: int | None = None,
    width: int | None = None, height: int | None = None,
) -> str:
    """Manage a window. close sends a polite close request (the app may ask to
    save — check with a screenshot). move needs x,y; resize needs width,height."""
    w = _find_window(window)
    hwnd = w["hwnd"]
    if action == "minimize":
        win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
    elif action == "maximize":
        win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
    elif action == "restore":
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    elif action == "close":
        verdict = safety.check_process_kill(w["process"], w["pid"], PROTECTED_PIDS,
                                            specific_pid=True)
        if not verdict.allowed and w["process"].lower() != "explorer.exe":
            return f"refused: {verdict.reason}"
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        LAUNCHED.pop(hwnd, None)
    elif action in ("move", "resize"):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        l, t, cw, ch = w["rect"]
        nx, ny = (x, y) if action == "move" and x is not None and y is not None else (l, t)
        nw, nh = (width, height) if action == "resize" and width and height else (cw, ch)
        win32gui.MoveWindow(hwnd, nx, ny, nw, nh, True)
    elif action in ("snap_left", "snap_right"):
        _focus(hwnd)
        inputsim.hotkey("win", "left" if action == "snap_left" else "right")
    _audit("window", action=action, title=w["title"])
    return f"{action}: {w['title']!r}"


# -------------------------------------------------------------------- programs
def _reclaim(dry_run: bool, heavy: bool = True) -> list[str]:
    """Close background windows Claude opened, oldest first. Never touches user windows."""
    fg = win32gui.GetForegroundWindow()
    alive = {w["hwnd"]: w for w in _top_windows()}
    for hwnd in [h for h in LAUNCHED if h not in alive]:
        LAUNCHED.pop(hwnd)
    victims = sorted((h for h in LAUNCHED if h != fg), key=lambda h: LAUNCHED[h]["launched_at"])
    closed = []
    for hwnd in victims:
        title = alive[hwnd]["title"]
        if not dry_run:
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            LAUNCHED.pop(hwnd, None)
        closed.append(title)
        if not dry_run:
            time.sleep(0.8)
            if resources.decide_launch(resources.snapshot(len(LAUNCHED)), LIMITS, heavy).ok:
                break
    return closed


@mcp.tool()
@_failsafe_guard
def launch_program(target: str, args: str = "", wait_seconds: float = 8,
                   auto_reclaim: bool = True) -> str:
    """Open a program, file, folder, URL or settings page: e.g. "notepad", "chrome",
    "code", "calc", "explorer", "C:\\\\Projects", "https://youtube.com",
    "ms-settings:bluetooth". Checks RAM/CPU first; if the machine is under pressure
    it closes background windows Claude itself opened (auto_reclaim) or refuses.
    Installers, download URLs and install commands are blocked."""
    if (blocked := _ensure_safe_text(f"{target} {args}".strip(), "launch_program")):
        return blocked

    heavy = not resources.is_light(target)
    decision = resources.decide_launch(resources.snapshot(len(LAUNCHED)), LIMITS, heavy)
    reclaimed: list[str] = []
    if not decision.ok and auto_reclaim:
        reclaimed = _reclaim(dry_run=False, heavy=heavy)
        decision = resources.decide_launch(resources.snapshot(len(LAUNCHED)), LIMITS, heavy)
    if not decision.ok:
        hogs = ", ".join(f"{p['name']} {p['memory_mb']}MB" for p in resources.top_processes(6))
        _audit("launch_refused", target=target, problems=decision.problems)
        return ("REFUSED to protect the system: " + "; ".join(decision.problems)
                + (f". Already closed my own windows: {reclaimed}" if reclaimed else "")
                + f". Biggest memory users: {hogs}. Ask the user which apps to close.")

    before = {w["hwnd"] for w in _top_windows()}
    try:
        # ShellExecute resolves App Paths ("chrome"), URIs, URLs, docs and folders.
        rc = win32api.ShellExecute(0, "open", target, args or None, None, win32con.SW_SHOWNORMAL)
    except win32api.error as e:
        return f"could not open '{target}': {e.strerror}"
    if rc <= 32:
        return f"could not open '{target}' (ShellExecute code {rc})"

    new: list[dict] = []
    deadline = time.time() + wait_seconds
    while time.time() < deadline and not new:
        time.sleep(0.4)
        new = [w for w in _top_windows() if w["hwnd"] not in before]
    for w in new:
        LAUNCHED[w["hwnd"]] = {"title": w["title"], "process": w["process"],
                               "launched_at": time.time()}
    if new:
        _set_target(new[0]["hwnd"])
    _audit("launch", target=target, args=args, windows=[w["title"] for w in new])
    msg = f"launched {target}"
    if reclaimed:
        msg += f" (first closed my background windows: {reclaimed})"
    if new:
        msg += "; new window(s): " + "; ".join(f"{w['title']!r} hwnd={w['hwnd']}" for w in new)
    else:
        msg += "; no new window yet (it may reuse an existing window or still be loading — screenshot to check)"
    return msg


@mcp.tool()
@_failsafe_guard
def close_program(target: str, force: bool = False, timeout: float = 5) -> str:
    """Close a program by process name ("notepad.exe"), PID, or window title.
    Graceful first (like clicking X); force=True terminates processes that remain
    after `timeout` seconds — that LOSES UNSAVED WORK, so only with user consent."""
    procs: list[psutil.Process] = []
    specific_pid = False
    if target.strip().isdigit():
        procs = [psutil.Process(int(target))]
        specific_pid = True
    else:
        name = target.lower()
        procs = [p for p in psutil.process_iter(["name"])
                 if (p.info["name"] or "").lower() in (name, name + ".exe")]
        if not procs:
            try:
                procs = [psutil.Process(_find_window(target)["pid"])]
                specific_pid = True
            except ValueError:
                return f"nothing running matches '{target}'"

    for p in procs:
        verdict = safety.check_process_kill(_proc_name(p.pid), p.pid, PROTECTED_PIDS,
                                            specific_pid=specific_pid)
        if not verdict.allowed:
            return f"refused: {verdict.reason}"

    pids = {p.pid for p in procs}
    windows = [w for w in _top_windows() if w["pid"] in pids]
    for w in windows:
        win32gui.PostMessage(w["hwnd"], win32con.WM_CLOSE, 0, 0)
        LAUNCHED.pop(w["hwnd"], None)
    _, alive = psutil.wait_procs(procs, timeout=timeout)

    if alive and force:
        names = sorted({_proc_name(p.pid) for p in alive})
        if not _ask_user("Claude — force close?",
                         f"{', '.join(names)} did not close normally.\n\n"
                         "Force-closing will LOSE ANY UNSAVED WORK in it. Force close?"):
            return f"user declined force-closing {names}; they are still running."
        for p in alive:
            try:
                p.terminate()
            except psutil.Error:
                pass
        _, alive = psutil.wait_procs(alive, timeout=3)
        for p in alive:
            try:
                p.kill()
            except psutil.Error:
                pass
    _audit("close", target=target, force=force, remaining=[p.pid for p in alive])
    if alive and not force:
        still = [w["title"] for w in _top_windows() if w["pid"] in {p.pid for p in alive}]
        return (f"asked {len(windows)} window(s) to close; {len(alive)} process(es) still running. "
                f"Likely a 'save changes?' dialog or a tray app: {still}. Screenshot and handle it, "
                "or ask the user before force=True.")
    return f"closed {target} ({len(procs)} process(es))"


@mcp.tool()
@_guard
def list_running_apps() -> str:
    """Programs with windows, grouped by process, with their memory use."""
    groups: dict[str, dict] = {}
    for w in _top_windows():
        g = groups.setdefault(w["process"], {"windows": [], "pids": set()})
        g["windows"].append(w["title"][:60])
        g["pids"].add(w["pid"])
    mem = {p["name"]: p["memory_mb"] for p in resources.top_processes(200)}
    rows = sorted(groups.items(), key=lambda kv: mem.get(kv[0], 0), reverse=True)
    return "\n".join(f"{name:<28} {mem.get(name, 0):>6} MB  {g['windows']}" for name, g in rows)


@mcp.tool()
@_guard
def system_status() -> str:
    """CPU, RAM, pagefile, disk, battery, top memory users, and what Claude opened."""
    report = resources.system_report()
    snap = resources.snapshot(len(LAUNCHED))
    report["can_launch_heavy_app"] = resources.decide_launch(snap, LIMITS, heavy=True).__dict__
    report["can_launch_light_app"] = resources.decide_launch(snap, LIMITS, heavy=False).__dict__
    report["top_memory"] = resources.top_processes(10)
    report["opened_by_claude"] = [v["title"] for v in LAUNCHED.values()]
    report["limits"] = LIMITS.__dict__
    return json.dumps(report, indent=1)


@mcp.tool()
@_guard
def reclaim_memory(dry_run: bool = True) -> str:
    """Free RAM by closing background windows Claude opened (never user-opened
    windows, never the foreground one). dry_run=True only lists what it would close."""
    before = resources.system_report()["ram_free_mb"]
    titles = _reclaim(dry_run)
    if dry_run:
        return f"would close: {titles or 'nothing (no background windows opened by Claude)'}"
    time.sleep(1)
    after = resources.system_report()["ram_free_mb"]
    return f"closed {titles or 'nothing'}; free RAM {before} MB -> {after} MB"


@mcp.tool()
@_guard
def wait(seconds: float = 1.0) -> str:
    """Pause for an app or page to finish loading (max 30s)."""
    time.sleep(max(0.0, min(seconds, 30.0)))
    return f"waited {seconds}s"


# -------------------------------------------------------------- privileged path
@mcp.tool()
@_guard
def privileged_action(command: str, reason: str) -> str:
    """Run a PowerShell command that the normal tools block (downloads, installs,
    package managers). Use only after the user asked for it in chat. A Windows
    Yes/No dialog then appears on the user's screen; nothing runs unless THEY
    click Yes (default No, auto-No after 2 minutes)."""
    approved = _ask_user(
        "Claude — permission required",
        f"Claude wants to run this command:\n\n{command}\n\nReason: {reason}\n\n"
        "This may download or install software. Allow it?",
    )
    if not approved:
        return "DENIED by the user (or timed out). Do not retry; ask the user what they want instead."
    _audit("PRIVILEGED", command=command, reason=reason, at=datetime.now().isoformat())
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, text=True, timeout=900,
    )
    out = (proc.stdout + proc.stderr).strip()
    return f"exit {proc.returncode}\n{out[-6000:]}"


@mcp.tool()
def control_status() -> str:
    """Whether Claude's control is ACTIVE or PAUSED by the user's kill switch, plus
    Claude's target window and cursor. Works even while paused. There is
    deliberately no tool to resume: only the user can (Ctrl+Alt+K or tray icon)."""
    paused = killswitch.STATE.is_paused()
    h = _TARGET["hwnd"]
    return json.dumps({
        "control": "PAUSED" if paused else "ACTIVE",
        "access_closed": killswitch.STATE.is_closed(),
        "kill_switch": "Ctrl+Alt+K pause/resume (or reopen closed); Ctrl+Alt+Q close access/hide HUD (user only)",
        "target_window": _title(h) if h and win32gui.IsWindow(h) else None,
        "user_cursor": list(win32api.GetCursorPos()),
        "hud_visible": _hud_visible(),
        "claude_cursor_overlay": _overlay_window_matches("WinFrameHud", visible_only=False),
        "overlay_hidden_from_screenshots": _overlay_window_matches("WinFrameHud", visible_only=False),
        "microphone_muted": killswitch.MIC_STATE.is_muted(),
        "tts_rate": killswitch.RATE_STATE.get(),
        "voice_activity": voice_io.read_state(),
    }, indent=1)


@mcp.tool()
def release_control() -> str:
    """Close desktop control for the agent and hide the HUD so the screen is free.

    Call this when the desktop task is finished or before ending your reply when
    you will not need desktop tools again. Access latches closed+paused, HUD/glow/
    virtual cursor hide, active speech/microphone stop, and every desktop/voice
    tool refuses until the USER reopens access (Ctrl+Alt+K, tray icon or the next
    tool's Yes/No access dialog). Safe to call while paused or already closed.
    Returns "CONTROL_CLOSED: ..." in all cases; never reopens access yourself."""
    already = killswitch.STATE.is_closed() and killswitch.STATE.is_paused()
    lifecycle.close_control("agent_release")
    _audit("CONTROL_RELEASED", reason="agent_release", already_closed=already)
    return ("CONTROL_CLOSED: HUD/glow hidden and access latched closed+paused. "
            "The screen is free; only the user can reopen with Ctrl+Alt+K, tray "
            "icon or an access dialog.")


def _voice_call(action: str, fn) -> str:
    try:
        return fn()
    except voice_io.VoiceInterrupted:
        _audit("VOICE_INTERRUPTED", action=action)
        return ("VOICE_INTERRUPTED: the user started speaking, so playback stopped. "
                "Call voice_inbox or voice_listen to read what the user said, then "
                "respond to it.")
    except voice_io.MicMuted:
        _audit("VOICE_MIC_MUTED", action=action)
        return ("MIC_MUTED: the user muted microphone input (HUD microphone button or "
                "Ctrl+Alt+M). Do not listen or ask spoken questions; continue without "
                "listening, use voice_say if speech is still appropriate, or wait for "
                "the user to unmute.")
    except voice_io.VoiceAborted as exc:
        _audit("VOICE_ABORTED", action=action, reason=exc.reason)
        return (f"VOICE_ABORTED: {exc.reason}. Audio stopped and microphone released. "
                "Stop and wait for the user.")
    except voice_io.NoSpeech:
        _audit("VOICE_NO_SPEECH", action=action)
        return ("NO_SPEECH: no speech was detected before the timeout. "
                "Ask the user again or continue without voice.")
    except voice_io.VoiceError as exc:
        _audit("VOICE_ERROR", action=action, error=str(exc)[:240])
        return f"error: {exc}"


def _voice_say_impl(text: str, voice_name: str = "", rate: int | None = None) -> str:
    normalized = (text or "").strip()
    effective_rate = killswitch.RATE_STATE.get() if rate is None else rate
    voice_io.speak(normalized, voice=voice_name or None, rate=rate,
                   stop_check=_voice_stop_reason)
    _audit("VOICE_SAY", chars=len(normalized), rate=effective_rate)
    return f"SPOKEN: {normalized[:160]}"


def _voice_timing(created_at) -> tuple[float, str]:
    try:
        created = float(created_at or 0)
    except (TypeError, ValueError):
        created = 0.0
    age = max(0.0, time.time() - created) if created > 0 else 0.0
    try:
        said_at = (datetime.fromtimestamp(created).astimezone().isoformat(timespec="seconds")
                   if created > 0 else "unknown")
    except (OSError, OverflowError, ValueError):
        said_at = "unknown"
    return age, said_at


def _format_voice_message(message: dict, action: str) -> str:
    text = str(message.get("text") or "")
    age, said_at = _voice_timing(message.get("created_at"))
    _audit("VOICE_LISTEN", action=action, chars=len(text),
           age_seconds=round(age, 1), said_at=said_at)
    return (f"USER_SAID: {text}\n"
            f"TIMING: age_seconds={age:.1f}, said_at={said_at}")


def _voice_listen_impl(timeout_seconds: float = 20.0,
                       min_created_at: float | None = None,
                       action: str = "listen") -> str:
    message = voice_io.listen_message(
        timeout_seconds=timeout_seconds, stop_check=_voice_stop_reason,
        min_created_at=min_created_at,
    )
    return _format_voice_message(message, action)


@mcp.tool()
@_guard
def voice_say(text: str, voice: str = "", rate: int | None = None) -> str:
    """Speak text aloud once through the local Windows SAPI voice (blocks until done).

    text: plain text to speak, 1-1500 characters. voice: optional case-insensitive
    SAPI voice description fragment from voice_status `tts_voices`; an empty or
    unmatched fragment uses the Russian SAPI voice when installed, otherwise the
    system default. rate: optional integer -10..10 (0 normal; negative slower,
    positive faster); omit to use the user's persisted HUD speech-rate setting
    (default 0, shown in voice_status.tts_rate).
    Returns "SPOKEN: <preview>", "VOICE_INTERRUPTED: ..." when playback stops
    because the user started speaking for ~2 s or pressed the stop button/hotkey
    (call voice_inbox/voice_listen to read the interrupting speech),
    "VOICE_ABORTED: ..." if the user pauses/closes access or hides the HUD
    during playback, or "error: ...". Audio stays local and does not change
    focus or clipboard. Works even while microphone input is muted. Prefer
    voice_ask for spoken questions."""
    return _voice_call("say", lambda: _voice_say_impl(text, voice, rate))


@mcp.tool()
@_guard
def voice_listen(timeout_seconds: float = 20.0, include_queued: bool = False) -> str:
    """Wait for and consume a NEW utterance captured by the background listener.

    timeout_seconds: total wait for fresh speech, 3..120 (default 20). By default
    only speech captured after this call is returned; older queued messages stay
    in the inbox for voice_inbox, so stale words are not mistaken for a reply.
    include_queued=True instead returns the oldest queued message immediately
    when one exists. While control is active, the HUD is visible and the
    microphone is enabled, the background listener continuously transcribes
    speech with the local Hex app and queues it; speech captured just before a
    microphone mute is still delivered.
    Returns "USER_SAID: <transcript>\\nTIMING: age_seconds=..., said_at=...",
    "NO_SPEECH: ..." on timeout, "VOICE_ABORTED: ..." if paused/closed/HUD
    hidden, "MIC_MUTED: ..." when muted with nothing queued/captured, or
    "error: ...". Check age_seconds before treating speech as a fresh reply."""
    since = None if include_queued else time.time()
    return _voice_call("listen", lambda: _voice_listen_impl(
        timeout_seconds, min_created_at=since))


@mcp.tool()
@_guard
def voice_inbox(timeout_seconds: float = 0.0, consume: bool = True) -> str:
    """Return speech the user said earlier that was queued by the background listener.

    Call this at the start of a voice turn, between long task steps, and before
    ending your reply: the background listener captures and transcribes speech
    even while you are busy or another tool is running. timeout_seconds (0..120,
    default 0) optionally waits for at least one message. consume=True (default)
    removes returned messages from the shared inbox; consume=False peeks.
    Returns JSON {"messages": [{"text": ..., "age_seconds": ..., "said_at": ...}],
    "microphone_muted": bool}; an empty list means nothing was said. age_seconds
    tells how long ago the user spoke (large values are old queued speech, not an
    immediate reply). Works with already queued messages even while the
    microphone is muted. Returns "VOICE_ABORTED: ..." if paused/closed/HUD hidden
    during a wait, or "error: ..."."""
    def run() -> str:
        messages = voice_io.inbox(timeout_seconds=timeout_seconds, consume=consume,
                                  stop_check=_voice_stop_reason)
        queued = []
        for message in messages:
            age, said_at = _voice_timing(message.get("created_at"))
            queued.append({
                "text": message.get("text", ""),
                "age_seconds": round(age, 1),
                "said_at": said_at,
            })
        _audit("VOICE_INBOX", count=len(queued), consume=bool(consume))
        return json.dumps({"messages": queued,
                           "microphone_muted": killswitch.MIC_STATE.is_muted()},
                          ensure_ascii=False)

    return _voice_call("inbox", run)


@mcp.tool()
@_guard
def voice_ask(text: str, timeout_seconds: float = 20.0,
              voice: str = "", rate: int | None = None) -> str:
    """Speak a question aloud, then wait for the user's fresh spoken reply.

    Convenience wrapper around voice_say + a short echo cooldown + voice_listen.
    text: brief question (1-1500 chars), one question at a time. voice/rate are
    passed to SAPI (rate None uses the user's persisted HUD speech-rate setting);
    timeout_seconds (3..120, default 20) bounds waiting for the
    reply after the question finishes. Older already-queued messages are ignored
    (read them separately with voice_inbox).
    Returns the same outcomes as voice_listen ("USER_SAID: ...\\nTIMING: ...",
    "NO_SPEECH: ...", "VOICE_ABORTED: ...", "MIC_MUTED: ...", "error: ..."); if
    the microphone is muted before the call, nothing is spoken and voice_ask
    returns "MIC_MUTED: ...". If the user starts speaking over the question
    (barge-in), playback stops and the interrupting speech is returned as
    "USER_SAID: ..." with fresh timing once uttered. If VOICE_ABORTED occurs
    before listening, no reply is awaited. Keep spoken replies short and
    conversational."""
    def run() -> str:
        if killswitch.MIC_STATE.is_muted():
            raise voice_io.MicMuted()
        started_at = time.time()
        try:
            _voice_say_impl(text, voice, rate)
        except voice_io.VoiceInterrupted as exc:
            _audit("VOICE_INTERRUPTED", action="ask", source=exc.source)
            if exc.source != "barge_in":
                raise
            return _voice_listen_impl(timeout_seconds, min_created_at=started_at,
                                      action="ask")
        stop = _voice_stop_reason()
        if stop:
            raise voice_io.VoiceAborted(stop)
        time.sleep(0.25)
        stop = _voice_stop_reason()
        if stop:
            raise voice_io.VoiceAborted(stop)
        return _voice_listen_impl(timeout_seconds, min_created_at=time.time(),
                                  action="ask")

    return _voice_call("ask", run)


@mcp.tool()
def voice_status() -> str:
    """Report local voice setup without using the microphone or speakers (read-only).

    Returns JSON with Hex CLI/version, selected STT model/language, SAPI voices,
    default microphone/output, audio-busy/activity flags, and control state. Works
    even while paused or access-closed so the user/agent can troubleshoot setup."""
    data = voice_io.status()
    data["control_paused"] = killswitch.STATE.is_paused()
    data["access_closed"] = killswitch.STATE.is_closed()
    data["microphone_muted"] = killswitch.MIC_STATE.is_muted()
    data["tts_rate"] = killswitch.RATE_STATE.get()
    data["hud_visible"] = _hud_visible()
    return json.dumps(data, ensure_ascii=False, indent=1)


@mcp.tool()
@_guard
def update_hud(
    title: str = "AI работает",
    tasks: list[str] | None = None,
    active: int = 0,
    clear: bool = False,
) -> str:
    """Update or clear the on-screen task panel (HUD) the user sees.

    title: short heading; tasks: list of short step descriptions;
    active: 0-based index of the current step (earlier steps are shown done,
    later pending); -1 shows all pending; >= len(tasks) shows all done.
    clear=True clears the custom task list back to the compact status panel
    (the HUD itself stays visible). Call this at task start, after each step,
    and with clear=True when done.
    """
    path = killswitch.STATE_DIR / "hud.json"
    if clear:
        for target_path in (path, killswitch.STATE_DIR / "activity.json"):
            try:
                target_path.unlink()
            except FileNotFoundError:
                pass
        _audit("HUD_CLEAR")
        return "HUD cleared."
    items = [str(t) for t in (tasks or [])][:12]
    target_title = ""
    try:
        h = _TARGET.get("hwnd")
        if h and win32gui.IsWindow(h):
            target_title = _title(h)
    except Exception:
        target_title = ""
    data = {
        "title": (title or "AI работает")[:80],
        "tasks": [t[:140] for t in items],
        "active": int(active),
        "target": target_title[:120],
        "updated_at": time.time(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    _audit("HUD", title=data["title"], tasks=len(items), active=data["active"])
    return f"HUD updated: {data['title']} ({len(items)} tasks, active={data['active']})."


_BATCH_ALLOWED = (
    "mouse_click", "mouse_drag", "mouse_move", "mouse_scroll", "type_text",
    "press_key", "hotkey", "ui_click", "focus_window", "window_action",
    "launch_program", "wait", "pixel_color",
)
_BATCH_ERROR_PREFIXES = (
    "error:", "PAUSED", "FAILSAFE", "LOCKED", "unknown ", "could not ",
    "cannot ", "refused:", "no window", "not found",
)


@mcp.tool()
@_guard
def batch(actions: list[dict], stop_on_error: bool = True) -> str:
    """Run up to 50 input/window actions in ONE tool call (saves agent turns).

    actions is a list of objects; each has "tool" and either its arguments at
    the top level or nested under "args":
      [{"tool": "ui_click", "name": "Овал", "window": "Paint"},
       {"tool": "mouse_drag", "x1": 100, "y1": 100, "x2": 220, "y2": 220,
        "duration": 0.25, "window": "Paint"},
       {"tool": "hotkey", "keys": ["ctrl", "z"], "window": "Paint"}]
    Allowed tools: mouse_click, mouse_drag, mouse_move, mouse_scroll, type_text,
    press_key, hotkey, ui_click, focus_window, window_action, launch_program,
    wait, pixel_color. Takes no screenshots; verify with one after the batch.
    Stops on first error (or pause/failsafe) by default; returns one line per
    executed action."""
    if len(actions) > 50:
        return "error: batch accepts at most 50 actions; split it up"
    allowed = {name: globals()[name] for name in _BATCH_ALLOWED}
    lines: list[str] = []
    ok = 0
    stopped = False
    for index, item in enumerate(actions, 1):
        if not isinstance(item, dict):
            lines.append(f"{index}. error: action must be an object")
            stopped = True
            break
        tool = str(item.get("tool") or "").strip()
        if tool not in allowed:
            lines.append(f"{index}. error: tool {tool!r} is not allowed in batch; "
                         f"use: {', '.join(_BATCH_ALLOWED)}")
            stopped = True
            break
        if "args" in item:
            args = item["args"]
            if not isinstance(args, dict):
                lines.append(f"{index}. {tool}: error: args must be an object")
                stopped = True
                break
        else:
            args = {k: v for k, v in item.items() if k != "tool"}
        try:
            result = allowed[tool](**args)
        except TypeError as exc:
            result = f"error: {exc}"
        except Exception as exc:  # keep the rest of the batch report useful
            result = f"error: {type(exc).__name__}: {exc}"
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False,
                                                                  default=str)
        one = " ".join(text.split())
        if len(one) > 280:
            one = one[:277] + "..."
        lines.append(f"{index}. {tool}: {one}")
        if text.startswith(_BATCH_ERROR_PREFIXES):
            stopped = True
            if stop_on_error:
                break
        else:
            ok += 1
    header = f"batch: {len(actions)} requested, {ok} ok"
    if stopped:
        header += " (stopped on error)" if stop_on_error else " (had errors)"
    return "\n".join([header, *lines])


if __name__ == "__main__":
    overlay_owner = _try_acquire_overlay_mutex()
    if overlay_owner:
        # Fresh installs have no state file: create it explicitly as ACTIVE so
        # Windows-MCP and the HUD agree there is nothing paused yet.
        if not killswitch.STATE.path.exists():
            killswitch.STATE.set_paused(False)
        # A HUD or heartbeat left over from a previous owner must not reappear.
        cleared = False
        for name in ("hud.json", "activity.json", "close.request"):
            try:
                (killswitch.STATE_DIR / name).unlink()
                cleared = True
            except FileNotFoundError:
                pass
        # Interrupted atomic writes from a killed process are junk; drop them too.
        for name in ("hud.tmp", "activity.tmp", "hud-pos.tmp", "control-state.tmp",
                     "voice-mute.tmp", "voice-rate.tmp", "hud.json.tmp",
                     "activity.json.tmp", "hud-pos.json.tmp"):
            try:
                (killswitch.STATE_DIR / name).unlink()
            except FileNotFoundError:
                pass
        voice_io.cleanup_startup()
        if cleared:
            _audit("HUD_STALE_CLEARED")
    _audit("server_start", pid=os.getpid(), protected=sorted(PROTECTED_PIDS),
           paused=killswitch.STATE.is_paused(), overlay_owner=overlay_owner)
    def _on_kill_switch(paused: bool) -> None:
        _audit("KILL_SWITCH", paused=paused)
        if not paused:
            _ensure_voice_daemon()
    killswitch.start_controller(on_change=_on_kill_switch)
    if overlay_owner:
        CURSOR = overlay.ClaudeCursor()
        _ensure_voice_daemon()
    else:
        CURSOR = _CursorProxy()
        threading.Thread(target=_overlay_watchdog, name="overlay-watchdog", daemon=True).start()
    lifecycle.register_session()
    _MAIN_STARTED = True
    try:
        mcp.run()
    finally:
        try:
            last_session = lifecycle.unregister_session()
            if last_session:
                lifecycle.close_control("last_session_disconnected")
                _audit("CONTROL_RELEASED", reason="last_session_disconnected")
            else:
                _audit("SESSION_END", pid=os.getpid())
        except Exception as exc:
            _audit("SHUTDOWN_CLEANUP_FAILED", error=str(exc)[:200])
