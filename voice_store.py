"""Persistent voice state files: HUD activity marker, inbox queue, daemon status."""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager

import atomic_io
import paths
import voice_errors
import winproc

STATE_STALE_SECONDS = 180.0
LIVE_STALE_SECONDS = 5.0
MAX_INBOX_MESSAGES = 20
MAX_INBOX_TEXT = 8000
INBOX_MUTEX_NAME = "Local\\WinFrameVoiceInbox"


def write_activity(mode: str, text: str = "") -> None:
    """Write the transient HUD voice marker (speaking/ambient/listening/transcribing)."""
    data = {
        "mode": mode,
        "text": (text or "")[:100],
        "updated_at": time.time(),
        "pid": os.getpid(),
    }
    try:
        atomic_io.write_json(paths.VOICE_STATE_PATH, data)
    except OSError:
        pass


def clear_activity() -> None:
    """Remove the HUD voice activity marker if present."""
    try:
        paths.VOICE_STATE_PATH.unlink()
    except OSError:
        pass


def read_activity() -> dict | None:
    """Return the current fresh voice activity marker, or None when idle/stale."""
    try:
        data = json.loads(paths.VOICE_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        age = time.time() - float(data.get("updated_at", 0))
    except (TypeError, ValueError):
        return None
    if age < -30 or age > STATE_STALE_SECONDS:
        return None
    return data


def write_live(text: str, started_at: float | None = None) -> None:
    """Publish fresh in-progress speech text for HUD and voice_inbox consumers."""
    normalized = (text or "").strip()
    if not normalized:
        return
    data = {
        "text": normalized[:MAX_INBOX_TEXT],
        "started_at": float(started_at or time.time()),
        "updated_at": time.time(),
        "pid": os.getpid(),
    }
    try:
        atomic_io.write_json(paths.VOICE_LIVE_PATH, data)
    except OSError:
        pass


def read_live() -> dict | None:
    """Return the fresh in-progress transcript marker, or None when idle/stale."""
    try:
        data = json.loads(paths.VOICE_LIVE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    text = str(data.get("text") or "").strip()
    if not text:
        return None
    try:
        age = time.time() - float(data.get("updated_at", 0))
    except (TypeError, ValueError):
        return None
    if age < -30 or age > LIVE_STALE_SECONDS:
        return None
    data["text"] = text[:MAX_INBOX_TEXT]
    return data


def clear_live() -> None:
    """Remove the in-progress transcript marker if present."""
    try:
        paths.VOICE_LIVE_PATH.unlink()
    except OSError:
        pass


@contextmanager
def inbox_lock():
    """Hold the cross-process inbox mutex for a short read-modify-write."""
    try:
        with winproc.named_mutex(INBOX_MUTEX_NAME, wait_seconds=2.0):
            yield
    except winproc.MutexBusy as exc:
        raise voice_errors.VoiceError("voice inbox is busy; try again") from exc


def inbox_read_unlocked() -> list[dict]:
    """Read inbox messages; caller must hold inbox_lock."""
    try:
        data = json.loads(paths.VOICE_INBOX_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    raw = data.get("messages") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    messages = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        try:
            created = float(item.get("created_at") or 0)
        except (TypeError, ValueError):
            continue
        messages.append({
            "id": str(item.get("id") or f"{int(created * 1_000_000)}"),
            "text": text.strip()[:MAX_INBOX_TEXT],
            "created_at": created,
            "duration": float(item.get("duration") or 0),
        })
    return messages[-MAX_INBOX_MESSAGES:]


def inbox_write_unlocked(messages: list[dict]) -> None:
    """Atomically write inbox messages; caller must hold inbox_lock."""
    atomic_io.write_json(paths.VOICE_INBOX_PATH, {"messages": messages})


def inbox_add(text: str, duration: float = 0.0) -> None:
    """Append one background utterance to the inbox, keeping the newest 20."""
    normalized = (text or "").strip()
    if not normalized:
        return
    message = {
        "id": f"{time.time_ns()}-{os.getpid()}",
        "text": normalized[:MAX_INBOX_TEXT],
        "created_at": time.time(),
        "duration": round(max(0.0, float(duration)), 3),
    }
    with inbox_lock():
        messages = inbox_read_unlocked()
        messages.append(message)
        if len(messages) > MAX_INBOX_MESSAGES:
            messages = messages[-MAX_INBOX_MESSAGES:]
        inbox_write_unlocked(messages)


def inbox_pop(consume: bool = True, all_messages: bool = True,
              min_created_at: float | None = None) -> list[dict]:
    """Return matching inbox messages (oldest first), optionally removing them."""
    with inbox_lock():
        messages = inbox_read_unlocked()

        def eligible(message: dict) -> bool:
            if min_created_at is None:
                return True
            return float(message.get("created_at") or 0) >= min_created_at

        if all_messages:
            selected = [m for m in messages if eligible(m)]
            if consume and selected:
                inbox_write_unlocked([m for m in messages if not eligible(m)])
            return selected
        for index, message in enumerate(messages):
            if eligible(message):
                if consume:
                    inbox_write_unlocked(messages[:index] + messages[index + 1:])
                return [message]
        return []


def inbox_count() -> int:
    """Return how many transcriptions are waiting in the inbox."""
    try:
        with inbox_lock():
            return len(inbox_read_unlocked())
    except Exception:
        return 0


def cleanup_temp(max_age_seconds: float = 3600.0) -> None:
    """Delete temporary voice recordings older than max_age_seconds."""
    cutoff = time.time() - max(60.0, max_age_seconds)
    try:
        for path in paths.VOICE_TMP_DIR.iterdir():
            if path.is_file() and path.suffix == ".wav":
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def read_daemon_status() -> dict | None:
    """Return the daemon status file contents, or None when absent/corrupt."""
    try:
        data = json.loads(paths.DAEMON_STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def write_daemon_status(data: dict) -> None:
    """Write daemon status atomically."""
    try:
        atomic_io.write_json(paths.DAEMON_STATUS_PATH, data)
    except OSError:
        pass


def clear_daemon_status(pid: int) -> None:
    """Remove the daemon status file when it belongs to pid."""
    try:
        data = read_daemon_status()
        if data and int(data.get("pid") or 0) == pid:
            paths.DAEMON_STATUS_PATH.unlink()
    except (OSError, ValueError, TypeError):
        pass
