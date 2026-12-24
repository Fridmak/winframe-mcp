"""Cross-process state: control pause/close, microphone mute, TTS rate, interrupt."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import atomic_io
import paths


class ControlState:
    """Shared paused/closed flag stored in ``control-state.json``.

    Missing file means active; an unreadable file fails safe to paused.
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else paths.CONTROL_STATE_PATH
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
            paused, closed = True, False
        self._cache = (mtime, paused, closed)
        return paused, closed

    def is_paused(self) -> bool:
        """Return True while desktop access is paused."""
        return self._read()[0]

    def is_closed(self) -> bool:
        """Return True while desktop access is latched closed (HUD hidden)."""
        return self._read()[1]

    def set_state(self, paused: bool, closed: bool = False) -> None:
        """Persist paused/closed flags atomically."""
        with self._lock:
            atomic_io.write_json(self.path, {
                "paused": paused,
                "closed": closed,
                "changed_at": time.time(),
            })
            self._cache = None

    def set_paused(self, paused: bool) -> None:
        """Set paused state and clear the closed latch."""
        self.set_state(paused, False)

    def close_access(self) -> None:
        """Latch paused+closed so the HUD hides and tools refuse calls."""
        self.set_state(True, True)

    def reopen(self) -> None:
        """Reopen active control (user action only)."""
        self.set_state(False, False)

    def toggle(self) -> bool:
        """Toggle pause; a closed state reopens instead. Returns the new paused flag."""
        paused, closed = self._read()
        if closed:
            self.set_state(False, False)
            return False
        new = not paused
        self.set_state(new, False)
        return new


STATE = ControlState()


class MicState:
    """Persistent microphone-input mute flag shared by servers and the HUD.

    A missing file means the microphone is enabled. An unreadable or corrupt
    file fails safe to muted so an agent cannot capture audio by accident.
    Ctrl+Alt+M and the HUD microphone button toggle it without pausing control.
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else paths.MIC_STATE_PATH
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
            atomic_io.write_json(self.path, {
                "muted": bool(muted),
                "changed_at": time.time(),
            })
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

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else paths.RATE_STATE_PATH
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
            atomic_io.write_json(self.path, {
                "rate": value,
                "changed_at": time.time(),
            })
            self._cache = None
        return value

    def adjust(self, delta: int) -> int:
        """Change the speech rate by delta (clamped) and return the new value."""
        return self.set(self._read() + int(delta))


RATE_STATE = RateState()

TTS_BACKENDS = ("sapi", "piper", "silero")


class TtsConfigState:
    """Persistent TTS backend and voice selection stored in ``voice-tts.json``.

    Missing or corrupt files fall back to Windows SAPI with the default voice;
    unknown backend names are rejected before writing.
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else paths.TTS_CONFIG_PATH
        self._lock = threading.Lock()
        self._cache: tuple[float, dict] | None = None

    def _read(self) -> dict:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return {"backend": "sapi", "voice": ""}
        if self._cache and self._cache[0] == mtime:
            return dict(self._cache[1])
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            backend = str(data["backend"]).strip().lower()
            if backend not in TTS_BACKENDS:
                raise ValueError("unknown backend")
            voice = str(data.get("voice") or "").strip()[:80]
        except (OSError, ValueError, KeyError, TypeError):
            backend, voice = "sapi", ""
        result = {"backend": backend, "voice": voice}
        self._cache = (mtime, result)
        return dict(result)

    def get(self) -> dict:
        """Return the configured {"backend", "voice"} selection, defaulting to SAPI."""
        return self._read()

    def set(self, backend: str, voice: str = "") -> dict:
        """Persist backend and voice; raises ValueError on unsupported backend or bad voice."""
        name = str(backend or "").strip().lower()
        if name not in TTS_BACKENDS:
            raise ValueError(f"unknown TTS backend: {backend}")
        selected = str(voice or "").strip()
        if len(selected) > 80 or any(c in selected for c in "\r\n\x00"):
            raise ValueError("voice must be a short single-line name")
        result = {"backend": name, "voice": selected}
        with self._lock:
            atomic_io.write_json(self.path, {
                "backend": name,
                "voice": selected,
                "changed_at": time.time(),
            })
            self._cache = None
        return dict(result)


TTS_CONFIG_STATE = TtsConfigState()


def request_speech_interrupt(source: str = "manual") -> None:
    """Ask an in-flight SAPI utterance to stop at its next monitor tick.

    source is "manual" (HUD button / Ctrl+Alt+S) or "barge_in" (user speech
    detected by the background listener).
    """
    try:
        atomic_io.write_json(paths.SPEECH_INTERRUPT_PATH, {
            "at": time.time(),
            "pid": os.getpid(),
            "source": source,
        })
    except OSError:
        pass


def clear_runtime_files() -> None:
    """Remove HUD, activity and voice markers written for an active session."""
    for path in (paths.HUD_PATH, paths.ACTIVITY_PATH, paths.VOICE_STATE_PATH,
                 paths.VOICE_LIVE_PATH, paths.SPEECH_QUEUE_PATH):
        try:
            path.unlink()
        except OSError:
            pass
