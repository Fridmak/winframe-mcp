"""Ordered background speech queue for non-blocking voice_say calls.

Agents enqueue text with ``voice_say(wait=False)``; a singleton detached
worker process (``voice.py --speech-worker``) speaks items in order through
``voice_tts.speak`` until the queue is empty or control becomes unavailable.
"""
from __future__ import annotations

import json
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import atomic_io
import paths
import voice_errors
import voice_tts
import winproc

MAX_SPEECH_QUEUE_ITEMS = 30
SPEECH_QUEUE_MUTEX = "Local\\WinFrameSpeechQueue"
SPEECH_WORKER_MUTEX = "Local\\WinFrameSpeechWorker"
SPEECH_WORKER_LAUNCH_MUTEX = "Local\\WinFrameSpeechWorkerLaunch"
WORKER_POLL_SECONDS = 0.08
AUDIO_BUSY_RETRY_SECONDS = 0.2


def gate_reason() -> str | None:
    """Return why queued speech must stop now, or None while playback is allowed."""
    import voice_daemon

    return voice_daemon.gate_reason()


@contextmanager
def _queue_lock():
    try:
        with winproc.named_mutex(SPEECH_QUEUE_MUTEX, wait_seconds=2.0):
            yield
    except winproc.MutexBusy as exc:
        raise voice_errors.VoiceError(
            "speech queue is busy; try again") from exc


def _read_unlocked() -> list[dict]:
    try:
        data = json.loads(paths.SPEECH_QUEUE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    raw = data.get("items") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    items = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        rate = entry.get("rate")
        if rate is not None:
            try:
                rate = max(-10, min(10, int(rate)))
            except (TypeError, ValueError):
                rate = None
        items.append({
            "id": str(entry.get("id") or f"{time.time_ns()}-{os.getpid()}"),
            "text": text.strip()[:voice_tts.MAX_SPEAK_CHARS],
            "voice": str(entry.get("voice") or "")[:80],
            "rate": rate,
            "created_at": float(entry.get("created_at") or time.time()),
        })
    return items[:MAX_SPEECH_QUEUE_ITEMS]


def _write_unlocked(items: list[dict]) -> None:
    if not items:
        try:
            paths.SPEECH_QUEUE_PATH.unlink()
        except OSError:
            pass
        return
    atomic_io.write_json(paths.SPEECH_QUEUE_PATH, {"items": items})


def enqueue(text: str, voice: str | None = None, rate: int | None = None) -> dict:
    """Validate and append one speech item, start the worker, and return the item.

    text must be 1-1500 characters; voice/rate follow voice_tts.speak rules.
    Raises VoiceError on invalid input or when the queue already holds
    MAX_SPEECH_QUEUE_ITEMS items.
    """
    normalized, selected_voice, rate_value = voice_tts.validate_speech_request(
        text, voice, rate)
    item = {
        "id": f"{time.time_ns()}-{os.getpid()}",
        "text": normalized,
        "voice": selected_voice,
        "rate": rate_value,
        "created_at": time.time(),
    }
    with _queue_lock():
        items = _read_unlocked()
        if len(items) >= MAX_SPEECH_QUEUE_ITEMS:
            raise voice_errors.VoiceError(
                f"speech queue is full ({MAX_SPEECH_QUEUE_ITEMS} items); "
                "wait for playback to finish before enqueueing more")
        items.append(item)
        _write_unlocked(items)
    ensure_worker()
    return item


def pop_next() -> dict | None:
    """Remove and return the oldest queued speech item, or None when empty."""
    with _queue_lock():
        items = _read_unlocked()
        if not items:
            return None
        item = items.pop(0)
        _write_unlocked(items)
        return item


def push_front(item: dict) -> None:
    """Put an item back at the front of the queue after a transient audio-busy retry."""
    with _queue_lock():
        items = _read_unlocked()
        existing_ids = {entry.get("id") for entry in items}
        if item.get("id") not in existing_ids:
            items.insert(0, item)
            _write_unlocked(items[:MAX_SPEECH_QUEUE_ITEMS])


def clear_queue() -> None:
    """Remove all queued speech items; never raises on lock or I/O failures."""
    try:
        with _queue_lock():
            try:
                paths.SPEECH_QUEUE_PATH.unlink()
            except OSError:
                pass
    except Exception:
        pass


def queue_count() -> int:
    """Return the number of speech items waiting for background playback."""
    try:
        with _queue_lock():
            return len(_read_unlocked())
    except Exception:
        return 0


def worker_running() -> bool:
    """Return whether the singleton speech queue worker process is alive."""
    return winproc.mutex_held(SPEECH_WORKER_MUTEX)


def ensure_worker() -> bool:
    """Start the detached speech worker when it is not already running."""
    try:
        with winproc.named_mutex(SPEECH_WORKER_LAUNCH_MUTEX, wait_seconds=3.0):
            if worker_running():
                return True
            script = Path(__file__).resolve().with_name("voice.py")
            import subprocess

            subprocess.Popen(
                [sys.executable, str(script), "--speech-worker"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, close_fds=True,
                creationflags=winproc.create_no_window(),
            )
            return True
    except Exception:
        return False


def _run_worker_loop() -> int:
    """Speak queued items in order while the caller holds the worker mutex."""
    while True:
        reason = gate_reason()
        if reason:
            clear_queue()
            return 0
        item = pop_next()
        if item is None:
            time.sleep(WORKER_POLL_SECONDS)
            continue
        try:
            voice_tts.speak(item["text"], voice=item.get("voice") or None,
                            rate=item.get("rate"), stop_check=gate_reason)
        except voice_errors.VoiceInterrupted:
            clear_queue()
        except voice_errors.VoiceAborted:
            clear_queue()
            return 0
        except voice_errors.VoiceError as exc:
            if "already in use" in str(exc).casefold():
                push_front(item)
                time.sleep(AUDIO_BUSY_RETRY_SECONDS)
            # Other per-item failures are dropped so the queue cannot stall.
        except Exception:
            pass


def speech_worker_loop() -> int:
    """Acquire the singleton worker mutex and play queued speech in order."""
    try:
        with winproc.named_mutex(SPEECH_WORKER_MUTEX, wait_seconds=0.0):
            return _run_worker_loop()
    except winproc.MutexBusy:
        return 0
    except Exception:
        return 1
