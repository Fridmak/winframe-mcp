"""Gate Windows-MCP system tools on the windows-control status panel.

System tools run only while the windows-control HUD is visible and control is
active. If the user closed access from the HUD/hotkey (panel hidden, paused),
the first tool call shows the user a Yes/No access request dialog; only a
physical Yes click reopens access. The server stays connected throughout.
"""
from __future__ import annotations

import ctypes
import functools
import inspect
import json
import os
import time
from ctypes import wintypes
from pathlib import Path

LOCKED_MSG = (
    "LOCKED: the windows-control status panel (HUD) is not visible on screen. "
    "Ask the user to press Ctrl+Alt+K to reopen access; do not try to work around it."
)
PAUSED_MSG = (
    "PAUSED by the user (windows-control kill switch). Every system MCP tool is "
    "disabled. Stop, tell the user you are paused, and wait for them to resume."
)
ACCESS_DENIED_MSG = (
    "ACCESS DENIED: the user declined or did not answer the access request. Access "
    "stays closed; do not retry automatically. Stop and wait for the user."
)
_user32 = ctypes.windll.user32


def _state_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "windows-control" / "control-state.json"


def read_state() -> tuple[bool, bool]:
    """Return (paused, closed); missing file means active (fresh install)."""
    path = _state_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, False
    except OSError:
        return True, False
    try:
        data = json.loads(raw)
        return bool(data["paused"]), bool(data.get("closed", False))
    except Exception:
        return True, False


def paused_state() -> bool:
    return read_state()[0]


def _reopen_state() -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"paused": False, "closed": False, "changed_at": time.time()}),
                   encoding="utf-8")
    os.replace(tmp, path)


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


def request_access(tool: str = "") -> bool:
    """Show a topmost default-No access dialog; only a user Yes reopens access."""
    flags = 0x00000004 | 0x00000020 | 0x00000100 | 0x00001000 | 0x00040000  # YESNO|QUESTION|DEFBUTTON2|SYSTEMMODAL|TOPMOST
    text = (
        "Агент просит доступ к управлению компьютером.\n\n"
        + (f"Инструмент: {tool}\n\n" if tool else "")
        + "Разрешить? Да - открыть плашку и выполнить действие; "
        "Нет - оставить доступ закрытым."
    )
    try:
        rc = _user32.MessageBoxTimeoutW(
            None, text, "WinFrame MCP - запрос доступа", flags, 0, 90_000)
    except Exception:
        return False
    if rc != 6:  # IDYES
        return False
    _reopen_state()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not hud_visible():
        time.sleep(0.05)
    return hud_visible()


def check_panel(tool: str = "") -> str | None:
    """Return refusal text, or None when the system tool may run."""
    paused, closed = read_state()
    if closed:
        if not request_access(tool):
            return ACCESS_DENIED_MSG
        paused, closed = False, False
    if not hud_visible():
        return LOCKED_MSG
    if paused:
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
        display_name = kwargs.get("name") or ""

        def register(fn):
            tool_name = display_name or getattr(fn, "__name__", "tool")
            if inspect.iscoroutinefunction(fn):
                @functools.wraps(fn)
                async def gated(*a, **k):
                    reason = check_panel(tool_name)
                    if reason:
                        return reason
                    return await fn(*a, **k)
            else:
                @functools.wraps(fn)
                def gated(*a, **k):
                    reason = check_panel(tool_name)
                    if reason:
                        return reason
                    return fn(*a, **k)
            return deco(gated)

        return register
