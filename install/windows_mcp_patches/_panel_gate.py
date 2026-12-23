"""Gate Windows-MCP system tools on the windows-control status panel.

The windows-control server owns the visible HUD and the pause/close state.
System tools refuse to run when that panel is missing (server closed via
Ctrl+Alt+Q) or the control state is paused.
"""
from __future__ import annotations

import ctypes
import functools
import inspect
import json
import os
from ctypes import wintypes
from pathlib import Path

LOCKED_MSG = (
    "LOCKED: the windows-control status panel (HUD) is not visible on screen. "
    "System tools are disabled until the user restarts windows_control; do not "
    "try to work around it."
)
PAUSED_MSG = (
    "PAUSED by the user (windows-control kill switch). Every system MCP tool is "
    "disabled. Stop, tell the user you are paused, and wait for them to resume."
)
_user32 = ctypes.windll.user32


def hud_visible() -> bool:
    """True when a visible top-level WasmGateHud window exists on this desktop."""
    found = False

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def callback(hwnd, _lparam):
        nonlocal found
        if _user32.IsWindowVisible(hwnd):
            cls = ctypes.create_unicode_buffer(128)
            _user32.GetClassNameW(hwnd, cls, 128)
            if cls.value.startswith("WasmGateHud"):
                found = True
                return False
        return True

    try:
        _user32.EnumWindows(callback, 0)
    except Exception:
        return False
    return found


def paused_state() -> bool:
    """Read the kill switch; a missing file on first run means active.

    Corrupt/unreadable existing state still fails closed to paused. A missing
    control-state.json is normal on a fresh install (nothing toggled yet) and
    the visible HUD already proves windows_control is running.
    """
    state = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "windows-control" / "control-state.json"
    try:
        raw = state.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        return bool(json.loads(raw)["paused"])
    except Exception:
        return True


def check_panel() -> str | None:
    """Return the refusal text, or None when system tools may run."""
    if not hud_visible():
        return LOCKED_MSG
    if paused_state():
        return PAUSED_MSG
    return None


class PanelGatedMCP:
    """Thin proxy around FastMCP that wraps every registered tool with the gate."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def tool(self, *args, **kwargs):
        deco = self._inner.tool(*args, **kwargs)

        def register(fn):
            if inspect.iscoroutinefunction(fn):
                @functools.wraps(fn)
                async def gated(*a, **k):
                    reason = check_panel()
                    if reason:
                        return reason
                    return await fn(*a, **k)
            else:
                @functools.wraps(fn)
                def gated(*a, **k):
                    reason = check_panel()
                    if reason:
                        return reason
                    return fn(*a, **k)
            return deco(gated)

        return register
