"""Pure input-routing logic: which route an action takes, and how Win32 input
messages are encoded. No Win32 calls here, so it is unit-testable."""
from __future__ import annotations

MODES = ("auto", "background", "real")


def _check_mode(mode: str) -> None:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")


def click_routes(mode: str, button: str, clicks: int) -> list[str]:
    """Ordered routes to try for a click.

    UI Automation patterns (Invoke/Toggle/...) only express a plain activation, so
    they are used for single left clicks only; right/middle/double clicks need real
    button messages.
    """
    _check_mode(mode)
    if mode == "real":
        return ["borrow"]
    routes = (["uia"] if button == "left" and clicks == 1 else []) + ["message"]
    return routes + (["borrow"] if mode == "auto" else [])


def is_chromium(window_class: str) -> bool:
    """Chrome, Edge and Electron apps (VS Code, Slack, Discord...)."""
    return window_class.startswith(("Chrome_WidgetWin_", "Chrome_RenderWidgetHost"))


def key_routes(mode: str, chromium: bool = False, text: bool = True) -> list[str]:
    """Routes for keyboard input. Chromium drops keyboard messages posted to a
    background window, so text goes through the UI Automation value instead;
    single key presses there (Enter, arrows) can only borrow."""
    _check_mode(mode)
    if mode == "real":
        return ["borrow"]
    if chromium:
        bg = ["uia_value"] if text else []
    else:
        bg = ["message"]
    return bg + (["borrow"] if mode == "auto" else [])


def make_lparam(x: int, y: int) -> int:
    """MAKELPARAM with signed 16-bit coordinates (client coords can be negative)."""
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


def wheel_wparam(delta: int, keys: int = 0) -> int:
    """WM_MOUSEWHEEL wParam: signed wheel delta in the high word, key state low."""
    return ((delta & 0xFFFF) << 16) | (keys & 0xFFFF)


def key_lparam(scan: int, up: bool = False, extended: bool = False) -> int:
    """WM_KEYDOWN/WM_KEYUP lParam: repeat 1, scan code, extended flag, and for key-up
    the previous-state and transition bits."""
    lp = 1 | ((scan & 0xFF) << 16)
    if extended:
        lp |= 1 << 24
    if up:
        lp |= (1 << 30) | (1 << 31)
    return lp


_BTN = {"left": ("L", "MK_LBUTTON"), "right": ("R", "MK_RBUTTON"), "middle": ("M", "MK_MBUTTON")}


def button_messages(button: str, clicks: int) -> list[tuple[str, str | int]]:
    """Message-name sequence for a click; a double click is down/up/dblclk/up, which
    is what Windows itself generates."""
    letter, mk = _BTN[button]
    down, up = (f"WM_{letter}BUTTONDOWN", mk), (f"WM_{letter}BUTTONUP", 0)
    seq = [down, up]
    for _ in range(max(1, clicks) - 1):
        seq += [(f"WM_{letter}BUTTONDBLCLK", mk), up]
    return seq
