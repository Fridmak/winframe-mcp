"""Process-session registry and safe control release for WinFrame.

Every MCP server process registers a small marker under
``%LOCALAPPDATA%\\winframe\\sessions``. Closing the last connected server
session releases desktop control (latches closed+paused and removes HUD/voice
markers) so an agent cannot disappear while leaving the HUD on screen.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import psutil

import killswitch

SESSIONS_DIR = killswitch.STATE_DIR / "sessions"


def _process_create_time(pid: int) -> float:
    try:
        return float(psutil.Process(pid).create_time())
    except (psutil.Error, OSError, ValueError):
        return 0.0


def _session_path(pid: int | None = None) -> Path:
    return SESSIONS_DIR / f"session-{os.getpid() if pid is None else int(pid)}.json"


def _read_session(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        pid = int(data["pid"])
        create_time = float(data["create_time"])
    except (KeyError, TypeError, ValueError):
        return None
    return {"pid": pid, "create_time": create_time,
            "started_at": float(data.get("started_at") or 0.0)}


def _is_live_session(data: dict) -> bool:
    pid = int(data["pid"])
    expected = float(data["create_time"])
    if expected <= 0:
        return False
    current = _process_create_time(pid)
    return current > 0 and abs(current - expected) < 1.0


def cleanup_stale_sessions() -> None:
    """Delete marker files whose PID/create_time no longer matches a live process."""
    try:
        paths = list(SESSIONS_DIR.glob("session-*.json"))
    except OSError:
        return
    for path in paths:
        data = _read_session(path)
        if data is None or not _is_live_session(data):
            try:
                path.unlink()
            except OSError:
                pass


def register_session(pid: int | None = None) -> Path:
    """Register this server process and return its marker path."""
    target_pid = os.getpid() if pid is None else int(pid)
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    cleanup_stale_sessions()
    path = _session_path(target_pid)
    data = {
        "pid": target_pid,
        "create_time": _process_create_time(target_pid),
        "started_at": time.time(),
    }
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)
    return path


def active_sessions() -> list[int]:
    """Return live registered server PIDs, removing stale marker files."""
    try:
        paths = list(SESSIONS_DIR.glob("session-*.json"))
    except OSError:
        return []
    active: list[int] = []
    for path in paths:
        data = _read_session(path)
        if data is not None and _is_live_session(data):
            active.append(int(data["pid"]))
        else:
            try:
                path.unlink()
            except OSError:
                pass
    return sorted(active)


def unregister_session(pid: int | None = None) -> bool:
    """Remove this process marker; return True when no live server session remains."""
    try:
        _session_path(pid).unlink()
    except OSError:
        pass
    cleanup_stale_sessions()
    return not active_sessions()


def close_control(reason: str = "agent_finished") -> None:
    """Latch desktop control closed+paused and remove HUD/voice runtime markers.

    The overlay hides itself when it sees the closed state; existing TTS and
    microphone capture stop through their normal stop checks. Only the user can
    reopen access (Ctrl+Alt+K, tray icon or the access-request dialog).
    """
    killswitch.STATE.close_access()
    killswitch.clear_runtime_files()
