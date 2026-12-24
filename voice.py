"""Local voice I/O for WinFrame: Hex speech-to-text and Windows SAPI text-to-speech.

Speech recognition reuses the user's installed Hex app and its local model
through `hex transcribe` (no duplicate models, no cloud calls). Speech output
uses the built-in Windows SAPI voice in a short-lived helper process so COM
stays off the MCP server thread and an active utterance can be interrupted
immediately when the user pauses or closes access.

Only one voice operation may own the audio devices at a time across all
WinFrame server processes; a named mutex enforces that. Temporary WAV files
live under the WinFrame state directory and are deleted in `finally`.

A single background listener process (`--daemon`, guarded by a named mutex)
continuously captures utterances while control is active, the HUD is visible
and microphone input is not muted. Each utterance is transcribed locally with
Hex and appended to `voice-inbox.json`; agents drain it with `inbox`/`listen`.
The listener closes the microphone immediately on pause/close/HUD loss/mute.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections import deque
from pathlib import Path

import killswitch

VOICE_STATE_PATH = killswitch.STATE_DIR / "voice.json"
VOICE_INBOX_PATH = killswitch.STATE_DIR / "voice-inbox.json"
DAEMON_STATUS_PATH = killswitch.STATE_DIR / "voice-daemon.json"
TMP_DIR = killswitch.STATE_DIR / "voice-tmp"

MAX_SPEAK_CHARS = 1500
MIN_LISTEN_SECONDS = 3.0
MAX_LISTEN_SECONDS = 120.0
MAX_INBOX_WAIT_SECONDS = 120.0
DEFAULT_LISTEN_SECONDS = 20.0
DEFAULT_SILENCE_SECONDS = 1.2
SAMPLE_RATE = 16000
BLOCK_FRAMES = 800  # 50 ms at 16 kHz
STATE_STALE_SECONDS = 180.0
TRANSCRIBE_TIMEOUT_SECONDS = 60.0
MAX_INBOX_MESSAGES = 20
MAX_INBOX_TEXT = 8000
MAX_DAEMON_TRANSCRIBERS = 4
DAEMON_HIDDEN_EXIT_SECONDS = 180.0
BARGE_IN_SPEECH_SECONDS = 2.0
MUTED_FLUSH_GRACE_SECONDS = 2.5
TENTATIVE_KEEP_SECONDS = 10.0
MAX_TENTATIVE_CAPTURES = 6

_AUDIO_MUTEX_NAME = "Local\\WinFrameVoiceAudio"
_INBOX_MUTEX_NAME = "Local\\WinFrameVoiceInbox"
_DAEMON_MUTEX_NAME = "Local\\WinFrameVoiceDaemon"
_DAEMON_LAUNCH_MUTEX_NAME = "Local\\WinFrameVoiceDaemonLaunch"
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")
_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$")


class VoiceError(RuntimeError):
    """Voice I/O could not run because of configuration, hardware or engine failure."""


class VoiceAborted(VoiceError):
    """The user paused/closed access or hid the HUD while voice I/O was active."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class VoiceInterrupted(VoiceError):
    """Playback stopped because the user spoke or pressed stop."""

    def __init__(self, reason: str = "the user started speaking",
                 source: str = "barge_in") -> None:
        super().__init__(reason)
        self.reason = reason
        self.source = source


class NoSpeech(RuntimeError):
    """Listening finished without a non-empty transcript."""


class MicMuted(RuntimeError):
    """The user muted microphone input (HUD button or Ctrl+Alt+M)."""


def _kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32


@contextlib.contextmanager
def audio_lock():
    """Acquire the cross-process audio lock, refusing immediately when busy."""
    kernel32 = _kernel32()
    handle = kernel32.CreateMutexW(None, 0, _AUDIO_MUTEX_NAME)
    if not handle:
        raise VoiceError("could not create the WinFrame voice audio mutex")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        raise VoiceError(
            "voice audio is already in use by another WinFrame session; "
            "wait for it to finish and try again"
        )
    try:
        yield
    finally:
        kernel32.CloseHandle(handle)


def audio_lock_busy() -> bool:
    """Return whether another voice operation currently owns the audio devices."""
    kernel32 = _kernel32()
    handle = kernel32.CreateMutexW(None, 0, _AUDIO_MUTEX_NAME)
    if not handle:
        return True
    if ctypes.get_last_error() == 183:
        kernel32.CloseHandle(handle)
        return True
    kernel32.CloseHandle(handle)
    return False


def _write_state(mode: str, text: str = "") -> None:
    data = {
        "mode": mode,
        "text": (text or "")[:100],
        "updated_at": time.time(),
        "pid": os.getpid(),
    }
    try:
        path = VOICE_STATE_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def clear_state() -> None:
    """Remove the HUD voice activity marker if present."""
    try:
        VOICE_STATE_PATH.unlink()
    except OSError:
        pass


def read_state() -> dict | None:
    """Return the current fresh voice activity marker, or None when idle/stale."""
    try:
        data = json.loads(VOICE_STATE_PATH.read_text(encoding="utf-8"))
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


def cleanup_temp(max_age_seconds: float = 3600.0) -> None:
    """Delete temporary voice recordings older than max_age_seconds.

    Recent files may belong to a voice action running in another workspace's
    server process, so startup cleanup must not touch them.
    """
    cutoff = time.time() - max(60.0, max_age_seconds)
    try:
        for path in TMP_DIR.iterdir():
            if path.is_file() and path.suffix == ".wav":
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def cleanup_startup() -> None:
    """Remove abandoned voice markers and stale recordings without racing active audio."""
    try:
        if not audio_lock_busy() and not daemon_running():
            clear_state()
    except Exception:
        pass
    cleanup_temp()


def _stop_reason(stop_check) -> str | None:
    if stop_check is None:
        return None
    try:
        reason = stop_check()
    except Exception:
        return "control state is unavailable"
    return str(reason) if reason else None


_BARGE_IN_SENTINEL = "__winframe_barge_in__"


def _interrupt_requested(since: float) -> str | None:
    """Return the stop source when a manual or barge-in stop was requested after since."""
    try:
        data = json.loads(killswitch.SPEECH_INTERRUPT_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or float(data.get("at") or 0) < since:
            return None
        source = str(data.get("source") or "manual")
        return source if source in ("manual", "barge_in") else "manual"
    except (OSError, ValueError, TypeError):
        return None


# ------------------------------------------------------------------ voice inbox
@contextlib.contextmanager
def _inbox_lock():
    """Hold the cross-process voice inbox mutex for a short read-modify-write."""
    kernel32 = _kernel32()
    deadline = time.monotonic() + 2.0
    while True:
        handle = kernel32.CreateMutexW(None, 0, _INBOX_MUTEX_NAME)
        if not handle:
            raise VoiceError("could not create the WinFrame voice inbox mutex")
        if ctypes.get_last_error() != 183:
            break
        kernel32.CloseHandle(handle)
        if time.monotonic() >= deadline:
            raise VoiceError("voice inbox is busy; try again")
        time.sleep(0.01)
    try:
        yield
    finally:
        kernel32.CloseHandle(handle)


def _inbox_read_unlocked() -> list[dict]:
    try:
        data = json.loads(VOICE_INBOX_PATH.read_text(encoding="utf-8"))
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


def _inbox_write_unlocked(messages: list[dict]) -> None:
    path = VOICE_INBOX_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps({"messages": messages}, ensure_ascii=False),
                   encoding="utf-8")
    os.replace(tmp, path)


def _inbox_add(text: str, duration: float = 0.0) -> None:
    """Append one background utterance to the shared inbox, keeping the newest 20."""
    normalized = (text or "").strip()
    if not normalized:
        return
    message = {
        "id": f"{time.time_ns()}-{os.getpid()}",
        "text": normalized[:MAX_INBOX_TEXT],
        "created_at": time.time(),
        "duration": round(max(0.0, float(duration)), 3),
    }
    with _inbox_lock():
        messages = _inbox_read_unlocked()
        messages.append(message)
        if len(messages) > MAX_INBOX_MESSAGES:
            messages = messages[-MAX_INBOX_MESSAGES:]
        _inbox_write_unlocked(messages)


def _inbox_pop(consume: bool = True, all_messages: bool = True,
               min_created_at: float | None = None) -> list[dict]:
    """Return matching inbox messages, oldest first, optionally removing them."""
    with _inbox_lock():
        messages = _inbox_read_unlocked()

        def eligible(message: dict) -> bool:
            if min_created_at is None:
                return True
            return float(message.get("created_at") or 0) >= min_created_at

        if all_messages:
            selected = [m for m in messages if eligible(m)]
            if consume and selected:
                _inbox_write_unlocked([m for m in messages if not eligible(m)])
            return selected
        for index, message in enumerate(messages):
            if eligible(message):
                if consume:
                    _inbox_write_unlocked(messages[:index] + messages[index + 1:])
                return [message]
        return []


def inbox_count() -> int:
    """Return how many background transcriptions are waiting in the inbox."""
    try:
        with _inbox_lock():
            return len(_inbox_read_unlocked())
    except Exception:
        return 0


def inbox(timeout_seconds: float = 0.0, consume: bool = True,
          stop_check=None) -> list[dict]:
    """Return queued background transcripts, optionally waiting up to timeout_seconds.

    Returns oldest messages first. With consume=True the returned messages are
    removed from the shared inbox; consume=False leaves them for later. Waits at
    most timeout_seconds (0..120, default 0) when the inbox is empty. While the
    microphone is muted with nothing queued yet, waits up to
    MUTED_FLUSH_GRACE_SECONDS for speech captured just before the mute to finish
    transcribing. Raises VoiceAborted if stop_check reports pause/close/HUD loss.
    """
    try:
        timeout = float(timeout_seconds)
    except (TypeError, ValueError) as exc:
        raise VoiceError("timeout_seconds must be a number from 0 to 120") from exc
    if not math.isfinite(timeout) or not 0.0 <= timeout <= MAX_INBOX_WAIT_SECONDS:
        raise VoiceError(f"timeout_seconds must be between 0 and "
                         f"{MAX_INBOX_WAIT_SECONDS:g}")
    deadline = time.monotonic() + timeout
    muted_deadline: float | None = None
    while True:
        messages = _inbox_pop(consume=consume, all_messages=True)
        if messages:
            return messages
        now = time.monotonic()
        muted = killswitch.MIC_STATE.is_muted()
        if timeout <= 0 and not muted:
            return []
        reason = _stop_reason(stop_check)
        if reason:
            raise VoiceAborted(reason)
        if muted:
            if muted_deadline is None:
                muted_deadline = now + MUTED_FLUSH_GRACE_SECONDS
                if timeout > 0:
                    muted_deadline = min(muted_deadline, deadline)
            if now >= muted_deadline:
                return []
        else:
            muted_deadline = None
        if timeout > 0 and now >= deadline:
            return []
        time.sleep(0.05)


# --------------------------------------------------------------- background daemon
_DAEMON_TRANSCRIBE_SLOTS = threading.Semaphore(MAX_DAEMON_TRANSCRIBERS)
_LAST_AMBIENT_HEARTBEAT = 0.0
_TENTATIVE_CAPTURES: list[dict] = []


def _hud_visible() -> bool:
    """True when any WinFrame HUD window is currently visible on screen."""
    try:
        import win32gui
    except Exception:
        return False
    found = False

    def callback(hwnd, _lparam):
        nonlocal found
        try:
            if (win32gui.IsWindowVisible(hwnd)
                    and win32gui.GetClassName(hwnd).startswith("WinFrameHud")):
                found = True
                return False
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(callback, None)
    except Exception:
        return False
    return found


def daemon_running() -> bool:
    """Return whether the singleton background voice listener currently exists."""
    kernel32 = _kernel32()
    handle = kernel32.CreateMutexW(None, 0, _DAEMON_MUTEX_NAME)
    if not handle:
        return False
    existed = ctypes.get_last_error() == 183
    kernel32.CloseHandle(handle)
    return existed


def _code_mtime() -> float:
    try:
        return Path(__file__).resolve().stat().st_mtime
    except OSError:
        return 0.0


def _read_daemon_status() -> dict | None:
    try:
        data = json.loads(DAEMON_STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _write_daemon_status() -> None:
    try:
        DAEMON_STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = DAEMON_STATUS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(),
                                   "started_at": time.time(),
                                   "code_mtime": _code_mtime()}), encoding="utf-8")
        os.replace(tmp, DAEMON_STATUS_PATH)
    except OSError:
        pass


def _clear_daemon_status() -> None:
    try:
        data = _read_daemon_status()
        if data and int(data.get("pid") or 0) == os.getpid():
            DAEMON_STATUS_PATH.unlink()
    except (OSError, ValueError, TypeError):
        pass


def _find_daemon_processes() -> list:
    """Find running voice.py --daemon processes (including the venv launcher pair)."""
    try:
        import psutil
    except Exception:
        return []
    found = []
    me = os.getpid()
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmdline = proc.info.get("cmdline") or []
            args = [str(arg) for arg in cmdline]
            if proc.pid == me:
                continue
            has_script = any(a.replace("\\", "/").endswith("/voice.py") for a in args)
            if has_script and "--daemon" in args:
                found.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        except Exception:
            continue
    return found


@contextlib.contextmanager
def _daemon_launch_lock():
    kernel32 = _kernel32()
    deadline = time.monotonic() + 3.0
    while True:
        handle = kernel32.CreateMutexW(None, 0, _DAEMON_LAUNCH_MUTEX_NAME)
        if not handle:
            raise VoiceError("could not create the WinFrame voice daemon launch mutex")
        if ctypes.get_last_error() != 183:
            break
        kernel32.CloseHandle(handle)
        if time.monotonic() >= deadline:
            raise VoiceError("voice daemon launch is busy; try again")
        time.sleep(0.02)
    try:
        yield
    finally:
        kernel32.CloseHandle(handle)


def ensure_daemon() -> bool:
    """Start the detached background listener, replacing a stale code version."""
    try:
        with _daemon_launch_lock():
            current_mtime = _code_mtime()
            if daemon_running():
                status = _read_daemon_status()
                try:
                    status_mtime = float(status.get("code_mtime") or 0) if status else 0.0
                except (TypeError, ValueError):
                    status_mtime = 0.0
                if status and abs(status_mtime - current_mtime) < 1e-6:
                    return True
                # Code changed (or a pre-versioning daemon is alive): replace it.
                stale = _find_daemon_processes()
                for proc in stale:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                if stale:
                    deadline = time.monotonic() + 1.5
                    while daemon_running() and time.monotonic() < deadline:
                        time.sleep(0.05)
                if daemon_running():
                    return False
            subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "--daemon"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, close_fds=True,
                creationflags=_create_no_window(),
            )
            return True
    except Exception:
        return False


def _daemon_gate_reason() -> str | None:
    if killswitch.STATE.is_closed():
        return "access closed by the user"
    if killswitch.STATE.is_paused():
        return "paused by the user"
    if not _hud_visible():
        return "the HUD is not visible"
    return None


def _daemon_control_reason() -> str | None:
    if killswitch.MIC_STATE.is_muted():
        return "microphone muted by the user"
    return _daemon_gate_reason()


def _daemon_capture_stop_reason() -> str | None:
    global _LAST_AMBIENT_HEARTBEAT
    reason = _daemon_control_reason()
    if reason:
        return reason
    if audio_lock_busy():
        return "assistant is speaking"
    now = time.monotonic()
    if now - _LAST_AMBIENT_HEARTBEAT >= 30.0:
        _LAST_AMBIENT_HEARTBEAT = now
        state = read_state()
        if state is None or state.get("mode") == "ambient":
            _write_state("ambient")
    return None


def _clear_ambient_state() -> None:
    state = read_state()
    if state and state.get("mode") == "ambient":
        clear_state()


def _daemon_transcribe_job(wav_path: Path, started_at: float) -> None:
    """Transcribe one captured utterance and append it to the inbox if still allowed.

    Microphone mute does not discard speech that was already captured before the
    user pressed mute; only pause/close/HUD loss cancels the transcription.
    """
    try:
        if _daemon_gate_reason():
            return
        model = resolve_model()
        language = resolve_language()
        text = _transcribe(str(wav_path), model, language,
                           stop_check=_daemon_gate_reason)
        if not text.strip() or _daemon_gate_reason():
            return
        _inbox_add(text, time.time() - started_at)
    except (VoiceAborted, NoSpeech, VoiceError):
        pass
    except Exception:
        pass
    finally:
        try:
            wav_path.unlink()
        except OSError:
            pass
        _DAEMON_TRANSCRIBE_SLOTS.release()


def _queue_capture_frames(frames: list, started_at: float) -> None:
    """Write captured frames to a temp WAV and start an async transcription job."""
    if not frames:
        return
    wav_path: Path | None = None
    try:
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="voice-", suffix=".wav", dir=str(TMP_DIR))
        os.close(fd)
        wav_path = Path(tmp_name)
        _write_wav(wav_path, frames, SAMPLE_RATE)
    except Exception:
        if wav_path is not None:
            try:
                wav_path.unlink()
            except OSError:
                pass
        return
    if not _DAEMON_TRANSCRIBE_SLOTS.acquire(blocking=False):
        try:
            wav_path.unlink()
        except OSError:
            pass
        return
    threading.Thread(target=_daemon_transcribe_job,
                     args=(wav_path, started_at),
                     name="voice-transcribe", daemon=True).start()


def _prune_tentative_captures() -> None:
    now = time.time()
    _TENTATIVE_CAPTURES[:] = [
        item for item in _TENTATIVE_CAPTURES
        if now - item["ended_at"] <= TENTATIVE_KEEP_SECONDS
    ][-MAX_TENTATIVE_CAPTURES:]


def _store_tentative_capture(frames: list, started_at: float) -> None:
    """Remember a short speech fragment heard during TTS in case the user mutes."""
    if not frames:
        return
    _TENTATIVE_CAPTURES.append({
        "frames": list(frames),
        "started_at": started_at,
        "ended_at": time.time(),
    })
    _TENTATIVE_CAPTURES[:] = _TENTATIVE_CAPTURES[-MAX_TENTATIVE_CAPTURES:]


def _flush_tentative_captures() -> None:
    """Queue recent tentative fragments when the user mutes after speaking."""
    _prune_tentative_captures()
    pending = list(_TENTATIVE_CAPTURES)
    _TENTATIVE_CAPTURES.clear()
    for item in pending:
        _queue_capture_frames(item["frames"], item["started_at"])


def _clear_tentative_captures() -> None:
    _TENTATIVE_CAPTURES.clear()


def _daemon_barge_in_monitor() -> None:
    """While TTS plays, listen for ~2 s of user speech and stop playback.

    Speech captured after a barge-in is still transcribed and queued once the
    user's utterance ends. Short sounds (< BARGE_IN_SPEECH_SECONDS) are discarded
    and normal listening resumes when playback ends. Stop reasons (pause,
    close, hidden HUD, mute) close the microphone immediately.
    """
    if _daemon_control_reason():
        return
    try:
        import numpy as np
        sd = _sd()
    except Exception:
        return
    block_seconds = BLOCK_FRAMES / SAMPLE_RATE
    threshold = 0.012
    noise_floor = 0.004
    speech_run = 0
    started = False
    pre_roll = deque(maxlen=6)
    captured: list = []
    speech_blocks = 0
    silence_frames = 0
    interrupt_sent = False
    started_at = 0.0
    try:
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=1,
                            dtype="float32", blocksize=BLOCK_FRAMES) as stream:
            while True:
                control_reason = _daemon_control_reason()
                if control_reason:
                    if control_reason == "microphone muted by the user":
                        if started and captured:
                            _store_tentative_capture(captured, started_at)
                        _flush_tentative_captures()
                    else:
                        _clear_tentative_captures()
                    return
                if not interrupt_sent and not audio_lock_busy():
                    if started and captured:
                        _store_tentative_capture(captured, started_at)
                    return
                data, _overflowed = stream.read(BLOCK_FRAMES)
                x = data[:, 0] if getattr(data, "ndim", 1) > 1 else data
                x = np.array(x, dtype=np.float32, copy=True).reshape(-1)
                rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
                if not started:
                    if rms >= threshold:
                        speech_run += 1
                        pre_roll.append(x)
                        if speech_run >= 2:
                            started = True
                            captured = list(pre_roll)
                            speech_blocks = 2
                            silence_frames = 0
                            started_at = time.time()
                    else:
                        speech_run = 0
                        pre_roll.append(x)
                        if rms < noise_floor:
                            noise_floor = 0.7 * noise_floor + 0.3 * rms
                        else:
                            noise_floor = 0.97 * noise_floor + 0.03 * rms
                        threshold = max(0.009, min(0.08, noise_floor * 3.5))
                else:
                    captured.append(x)
                    if rms >= threshold * 0.65:
                        speech_blocks += 1
                        silence_frames = 0
                    else:
                        silence_frames += 1
                    if (not interrupt_sent
                            and speech_blocks * block_seconds >= BARGE_IN_SPEECH_SECONDS):
                        interrupt_sent = True
                        killswitch.request_speech_interrupt("barge_in")
                    if interrupt_sent and silence_frames * block_seconds >= DEFAULT_SILENCE_SECONDS:
                        break
                    if (not interrupt_sent
                            and silence_frames * block_seconds >= DEFAULT_SILENCE_SECONDS):
                        # Too short to interrupt TTS; remember it briefly in case
                        # the user finishes and presses microphone mute.
                        _store_tentative_capture(captured, started_at)
                        started = False
                        speech_run = 0
                        pre_roll.clear()
                        captured = []
                        speech_blocks = 0
                        silence_frames = 0
                        if not audio_lock_busy():
                            return
    except Exception:
        return
    if interrupt_sent and captured:
        _queue_capture_frames(captured, started_at)


def _daemon_loop() -> int:
    """Continuously capture and queue utterances while control and mic are active."""
    global _LAST_AMBIENT_HEARTBEAT
    kernel32 = _kernel32()
    handle = kernel32.CreateMutexW(None, 0, _DAEMON_MUTEX_NAME)
    if not handle:
        return 1
    if ctypes.get_last_error() == 183:
        kernel32.CloseHandle(handle)
        return 0
    _write_daemon_status()
    hidden_since: float | None = None
    try:
        while True:
            now = time.monotonic()
            control_reason = _daemon_control_reason()
            if control_reason:
                _prune_tentative_captures()
                if control_reason == "microphone muted by the user":
                    _flush_tentative_captures()
                else:
                    _clear_tentative_captures()
                _clear_ambient_state()
                if _hud_visible():
                    hidden_since = None
                else:
                    if hidden_since is None:
                        hidden_since = now
                    elif now - hidden_since >= DAEMON_HIDDEN_EXIT_SECONDS:
                        return 0
                time.sleep(0.12)
                continue
            if audio_lock_busy():
                _clear_ambient_state()
                _daemon_barge_in_monitor()
                _prune_tentative_captures()
                if audio_lock_busy():
                    time.sleep(0.1)
                continue
            hidden_since = None
            _write_state("ambient")
            _LAST_AMBIENT_HEARTBEAT = time.monotonic()
            try:
                TMP_DIR.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(
                    prefix="voice-", suffix=".wav", dir=str(TMP_DIR))
                os.close(fd)
            except OSError:
                time.sleep(0.5)
                continue
            wav_path = Path(tmp_name)
            started_at = time.time()
            try:
                _record_wav(wav_path, 3600.0, DEFAULT_SILENCE_SECONDS,
                            stop_check=_daemon_capture_stop_reason,
                            flush_on_mute=True)
            except (MicMuted, VoiceAborted, NoSpeech, VoiceError):
                _clear_ambient_state()
                try:
                    wav_path.unlink()
                except OSError:
                    pass
                if _daemon_control_reason() or audio_lock_busy():
                    time.sleep(0.08)
                continue
            except Exception:
                _clear_ambient_state()
                try:
                    wav_path.unlink()
                except OSError:
                    pass
                time.sleep(0.3)
                continue
            _clear_ambient_state()
            if not _DAEMON_TRANSCRIBE_SLOTS.acquire(blocking=False):
                try:
                    wav_path.unlink()
                except OSError:
                    pass
                continue
            threading.Thread(target=_daemon_transcribe_job,
                             args=(wav_path, started_at),
                             name="voice-transcribe", daemon=True).start()
    finally:
        _clear_ambient_state()
        _clear_daemon_status()
        kernel32.CloseHandle(handle)


def _hex_settings() -> dict:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    path = Path(appdata) / "hex" / "settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def _validate_model(value: str | None) -> str:
    text = (value or "").strip()
    if not text or not _MODEL_RE.fullmatch(text):
        raise VoiceError(
            "model must be a Hex model id such as gigaam_v3 or whisper_large_v3_turbo"
        )
    return text


def _validate_language(value: str | None) -> str:
    text = (value or "").strip()
    if not text or not _LANGUAGE_RE.fullmatch(text):
        raise VoiceError("language must be a BCP-47 code such as ru or en")
    return text


def resolve_model(model: str | None = None) -> str:
    """Choose the speech model from the argument, env, Hex settings, or default."""
    if model and str(model).strip():
        return _validate_model(model)
    env = os.environ.get("WINFRAME_VOICE_MODEL", "").strip()
    if env:
        return _validate_model(env)
    transcription = _hex_settings().get("transcription")
    if isinstance(transcription, dict) and transcription.get("model"):
        try:
            return _validate_model(str(transcription["model"]))
        except VoiceError:
            pass
    return "gigaam_v3"


def resolve_language(language: str | None = None) -> str:
    """Choose the speech language from the argument, env, Hex settings, or default."""
    if language and str(language).strip():
        return _validate_language(language)
    env = os.environ.get("WINFRAME_VOICE_LANGUAGE", "").strip()
    if env:
        return _validate_language(env)
    transcription = _hex_settings().get("transcription")
    if isinstance(transcription, dict) and transcription.get("language"):
        try:
            return _validate_language(str(transcription["language"]))
        except VoiceError:
            pass
    return "ru"


def _find_hex() -> str:
    env = os.environ.get("WINFRAME_HEX", "").strip()
    if env:
        candidate = Path(env)
        if candidate.is_file():
            return str(candidate)
        raise VoiceError("WINFRAME_HEX does not point to a hex executable")
    found = shutil.which("hex")
    if found:
        return found
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    for candidate in (
        Path(appdata) / "hex" / "bin" / "hex.com",
        Path(appdata) / "hex" / "bin" / "hex.exe",
        Path.home() / ".local" / "bin" / "hex.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    raise VoiceError(
        "Hex is not installed or not on PATH; install Hex from https://anoma.ly/hex/windows "
        "and run it once to download a speech model (or set WINFRAME_HEX)"
    )


def _terminate(proc: subprocess.Popen, grace: float = 0.5) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _create_no_window() -> int:
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _run_monitored(cmd: list[str], *, timeout: float, stop_check=None,
                   input_bytes: bytes | None = None) -> tuple[int, str, str]:
    kwargs = {}
    if input_bytes is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["stdin"] = subprocess.PIPE
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=_create_no_window(), **kwargs,
    )
    try:
        if input_bytes is not None and proc.stdin is not None:
            try:
                proc.stdin.write(input_bytes)
                proc.stdin.close()
            except OSError:
                pass
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            reason = _stop_reason(stop_check)
            if reason:
                _terminate(proc)
                raise VoiceAborted(reason)
            if time.monotonic() >= deadline:
                _terminate(proc)
                raise VoiceError(f"voice helper timed out after {timeout:.0f}s")
            time.sleep(0.05)
        out, err = proc.communicate(timeout=2)
        return (proc.returncode, out.decode("utf-8", "replace"),
                err.decode("utf-8", "replace"))
    finally:
        if proc.poll() is None:
            _terminate(proc)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except Exception:
                pass


# ------------------------------------------------------------------ text-to-speech
def _tts_worker_say(text: str, voice: str, rate: int) -> int:
    """Run inside the short-lived helper process: speak synchronously via SAPI."""
    try:
        import pythoncom
        import win32com.client
    except Exception as exc:
        sys.stderr.write(f"SAPI COM support is unavailable: {exc}\n")
        return 1
    pythoncom.CoInitialize()
    try:
        speaker = win32com.client.Dispatch("SAPI.SpVoice")
        tokens = speaker.GetVoices()
        wanted = (voice or "").strip().casefold()
        chosen = None
        if wanted:
            for index in range(tokens.Count):
                token = tokens.Item(index)
                if wanted in str(token.GetDescription()).casefold():
                    chosen = token
                    break
        if chosen is None:
            for index in range(tokens.Count):
                token = tokens.Item(index)
                description = str(token.GetDescription())
                try:
                    language = str(token.GetAttribute("Language"))
                except Exception:
                    language = ""
                if "russian" in description.casefold() or language.strip().lower() in ("419", "0x419"):
                    chosen = token
                    break
        if chosen is not None:
            speaker.Voice = chosen
        speaker.Rate = max(-10, min(10, int(rate)))
        speaker.Volume = 100
        speaker.Speak(text, 0)
        return 0
    except Exception as exc:
        sys.stderr.write(f"SAPI speak failed: {type(exc).__name__}: {exc}\n")
        return 1
    finally:
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass


def _tts_worker_voices() -> int:
    """Run inside the helper process: print one SAPI voice description per line."""
    try:
        import pythoncom
        import win32com.client
    except Exception:
        return 1
    pythoncom.CoInitialize()
    try:
        speaker = win32com.client.Dispatch("SAPI.SpVoice")
        tokens = speaker.GetVoices()
        for index in range(tokens.Count):
            print(str(tokens.Item(index).GetDescription()))
        return 0
    except Exception:
        return 1
    finally:
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass


def _run_tts(text: str, voice: str, rate: int, stop_check=None) -> None:
    reason = _stop_reason(stop_check)
    if reason:
        raise VoiceAborted(reason)
    cmd = [sys.executable, str(Path(__file__).resolve()), "--tts-worker",
           "--voice", voice, "--rate", str(rate)]
    timeout = min(180.0, max(15.0, 8.0 + len(text) * 0.35))
    rc, _out, err = _run_monitored(cmd, timeout=timeout, stop_check=stop_check,
                                   input_bytes=text.encode("utf-8"))
    if rc != 0:
        detail = err.strip()[-300:] or f"exit code {rc}"
        raise VoiceError(f"Windows SAPI speech failed: {detail}")


def _list_tts_voices() -> list[str]:
    try:
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--tts-voices"],
            capture_output=True, timeout=8, stdin=subprocess.DEVNULL,
            creationflags=_create_no_window(),
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.decode("utf-8", "replace").splitlines()
            if line.strip()]


def speak(text: str, voice: str | None = None, rate: int | None = None,
          stop_check=None) -> None:
    """Speak text aloud through Windows SAPI and block until playback finishes.

    rate: integer -10..10 (0 normal; negative slower, positive faster) or None
    to use the user's persisted HUD rate setting (default 0). Raises VoiceError
    for invalid input, a busy audio lock, or SAPI failure. Raises VoiceAborted
    when stop_check returns a reason before or during playback; the helper
    process is terminated so playback stops at once. Raises VoiceInterrupted
    when the user speaks over playback or presses the stop button/hotkey. The
    voice is chosen by case-insensitive description fragment, or defaults to
    the Russian SAPI voice (falling back to the system default).
    """
    normalized = (text or "").strip()
    if not normalized:
        raise VoiceError("text must not be empty")
    if len(normalized) > MAX_SPEAK_CHARS:
        raise VoiceError(f"text is too long ({len(normalized)} chars); "
                         f"maximum is {MAX_SPEAK_CHARS}")
    if "\x00" in normalized:
        raise VoiceError("text must not contain NUL characters")
    selected_voice = (voice or "").strip()
    if len(selected_voice) > 80 or any(c in selected_voice for c in "\r\n\x00"):
        raise VoiceError("voice name must be a short single-line SAPI voice description")
    if rate is None:
        rate_value = killswitch.RATE_STATE.get()
    else:
        try:
            rate_value = int(rate)
        except (TypeError, ValueError) as exc:
            raise VoiceError("rate must be an integer from -10 to 10") from exc
        if not -10 <= rate_value <= 10:
            raise VoiceError("rate must be an integer from -10 to 10")
    reason = _stop_reason(stop_check)
    if reason:
        raise VoiceAborted(reason)
    with audio_lock():
        reason = _stop_reason(stop_check)
        if reason:
            raise VoiceAborted(reason)
        try:
            killswitch.SPEECH_INTERRUPT_PATH.unlink()
        except OSError:
            pass
        started_at = time.time()

        def stop_or_barge() -> str | None:
            reason = _stop_reason(stop_check)
            if reason:
                return reason
            source = _interrupt_requested(started_at)
            if source:
                return f"{_BARGE_IN_SENTINEL}:{source}"
            return None

        _write_state("speaking", normalized[:100])
        try:
            try:
                _run_tts(normalized, selected_voice, rate_value, stop_or_barge)
            except VoiceAborted as exc:
                prefix = f"{_BARGE_IN_SENTINEL}:"
                if exc.reason.startswith(prefix):
                    source = exc.reason[len(prefix):]
                    if source == "barge_in":
                        raise VoiceInterrupted("the user started speaking", source="barge_in") from None
                    raise VoiceInterrupted("speech was stopped by the user", source="manual") from None
                raise
        finally:
            clear_state()
            try:
                killswitch.SPEECH_INTERRUPT_PATH.unlink()
            except OSError:
                pass


# ----------------------------------------------------------------- speech-to-text
def _transcribe(wav_path: str, model: str, language: str, stop_check=None) -> str:
    hex_exe = _find_hex()
    cmd = [hex_exe, "transcribe", wav_path, "--model", model, "--language", language]
    rc, out, err = _run_monitored(cmd, timeout=TRANSCRIBE_TIMEOUT_SECONDS,
                                  stop_check=stop_check)
    if rc != 0:
        detail = (err.strip() or out.strip())[-400:] or f"exit code {rc}"
        raise VoiceError(
            f"Hex transcription failed (exit {rc}): {detail}. "
            "Make sure Hex is installed, the selected model is downloaded, and "
            "the model/language match (see Hex model list)."
        )
    text = out.strip()
    if not text:
        raise NoSpeech()
    return text


def _sd():
    try:
        import sounddevice as sd
    except Exception as exc:
        raise VoiceError(
            "sounddevice is not installed; run install.ps1 (or uv pip install sounddevice) "
            "to enable microphone input"
        ) from exc
    return sd


def _write_wav(path: Path, frames: list, sr: int = SAMPLE_RATE) -> None:
    import numpy as np
    samples = np.concatenate(frames) if frames else np.zeros(0, dtype=np.float32)
    samples = np.clip(samples, -1.0, 1.0)
    pcm = (samples * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sr)
        wav.writeframes(pcm.tobytes())


def _record_wav(path: Path, timeout_seconds: float, silence_seconds: float,
                stop_check=None, flush_on_mute: bool = False) -> None:
    """Record one utterance to a 16 kHz mono WAV, ending on trailing silence.

    Raises VoiceAborted if stop_check reports a reason, VoiceError on audio
    failure, NoSpeech when no speech starts within timeout_seconds, and MicMuted
    if microphone input is muted. With flush_on_mute=True, speech already
    captured when the user presses mute is still written to the WAV instead of
    being discarded (the microphone stream closes immediately either way).
    """
    if killswitch.MIC_STATE.is_muted():
        raise MicMuted()
    reason = _stop_reason(stop_check)
    if reason:
        raise VoiceAborted(reason)
    sd = _sd()
    try:
        import numpy as np
    except Exception as exc:
        raise VoiceError("numpy is required for microphone input") from exc

    block_seconds = BLOCK_FRAMES / SAMPLE_RATE
    noise_floor = 0.001
    threshold = 0.005
    speech_run = 0
    started = False
    silence_frames = 0
    blocks_read = 0
    elapsed = 0.0
    pre_roll = deque(maxlen=6)
    captured: list = []

    try:
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=1,
                            dtype="float32", blocksize=BLOCK_FRAMES) as stream:
            while True:
                if killswitch.MIC_STATE.is_muted():
                    if flush_on_mute and started and captured:
                        break
                    raise MicMuted()
                reason = _stop_reason(stop_check)
                if reason:
                    raise VoiceAborted(reason)
                data, _overflowed = stream.read(BLOCK_FRAMES)
                x = data[:, 0] if getattr(data, "ndim", 1) > 1 else data
                x = np.array(x, dtype=np.float32, copy=True).reshape(-1)
                if x.size:
                    rms = float(np.sqrt(np.mean(x * x)))
                else:
                    rms = 0.0
                blocks_read += 1
                elapsed = blocks_read * block_seconds

                if not started:
                    if rms >= threshold:
                        speech_run += 1
                        pre_roll.append(x)
                        if speech_run >= 2:
                            started = True
                            captured = list(pre_roll)
                            silence_frames = 0
                    else:
                        speech_run = 0
                        pre_roll.append(x)
                        if rms < threshold:
                            if rms < noise_floor:
                                noise_floor = 0.7 * noise_floor + 0.3 * rms
                            else:
                                noise_floor = 0.97 * noise_floor + 0.03 * rms
                            threshold = max(0.004, min(0.05, noise_floor * 3.5))
                else:
                    captured.append(x)
                    if rms < threshold * 0.65:
                        silence_frames += 1
                    else:
                        silence_frames = 0
                    if silence_frames * block_seconds >= silence_seconds:
                        break

                if elapsed >= timeout_seconds:
                    break
    except (VoiceAborted, MicMuted):
        raise
    except VoiceError:
        raise
    except Exception as exc:
        raise VoiceError(f"microphone capture failed: {type(exc).__name__}: {exc}") from exc

    if not started or not captured:
        raise NoSpeech()
    _write_wav(path, captured, SAMPLE_RATE)


def _wait_for_message(timeout_seconds: float, stop_check=None,
                      min_created_at: float | None = None) -> dict | None:
    """Wait for and consume one inbox message dict, or return None at the deadline.

    Messages already queued are returned even while microphone input is muted.
    If muted with an empty queue, waits up to MUTED_FLUSH_GRACE_SECONDS for
    speech captured just before the mute to finish transcribing, then raises
    MicMuted.
    """
    deadline = time.monotonic() + timeout_seconds
    muted_deadline: float | None = None
    while True:
        reason = _stop_reason(stop_check)
        if reason:
            raise VoiceAborted(reason)
        messages = _inbox_pop(consume=True, all_messages=False,
                              min_created_at=min_created_at)
        if messages:
            return messages[0]
        now = time.monotonic()
        if killswitch.MIC_STATE.is_muted():
            if muted_deadline is None:
                muted_deadline = min(deadline, now + MUTED_FLUSH_GRACE_SECONDS)
            if now >= muted_deadline:
                raise MicMuted()
        else:
            muted_deadline = None
        if now >= deadline:
            return None
        time.sleep(0.05)


def listen_message(timeout_seconds: float = DEFAULT_LISTEN_SECONDS, stop_check=None,
                   min_created_at: float | None = None) -> dict:
    """Return the next captured utterance message dict from the background listener.

    timeout_seconds is the total wait when no queued utterance is available
    (3..120, default 20). The background listener captures speech only while
    control is active, the HUD is visible and the microphone is enabled, and
    queues each locally transcribed utterance. An already queued utterance is
    returned immediately and consumed, even if the microphone has since been
    muted. min_created_at ignores older queued messages (voice_ask and
    voice_listen use it to wait for fresh speech). The returned dict contains
    text, created_at, duration and id. Raises NoSpeech on timeout, VoiceAborted
    if stop_check reports pause/close/HUD loss, MicMuted when muted with no
    queued or just-captured speech after a short flush grace, and VoiceError on
    invalid input.
    """
    try:
        timeout = float(timeout_seconds)
    except (TypeError, ValueError) as exc:
        raise VoiceError("timeout_seconds must be a number from 3 to 120") from exc
    if not math.isfinite(timeout) or not MIN_LISTEN_SECONDS <= timeout <= MAX_LISTEN_SECONDS:
        raise VoiceError(f"timeout_seconds must be between {MIN_LISTEN_SECONDS:g} "
                         f"and {MAX_LISTEN_SECONDS:g}")
    reason = _stop_reason(stop_check)
    if reason:
        raise VoiceAborted(reason)
    ensure_daemon()
    message = _wait_for_message(timeout, stop_check, min_created_at)
    if message is None:
        raise NoSpeech()
    return message


def listen(timeout_seconds: float = DEFAULT_LISTEN_SECONDS, stop_check=None,
           min_created_at: float | None = None) -> str:
    """Return only the transcript text from listen_message (compatibility helper)."""
    return str(listen_message(timeout_seconds, stop_check, min_created_at).get("text", ""))


def status() -> dict:
    """Return a JSON-serializable snapshot of local voice configuration and devices."""
    result: dict = {
        "tts_backend": "Windows SAPI",
        "stt_backend": "Hex local transcription",
        "model": None,
        "language": None,
        "hex_cli": None,
        "hex_version": None,
        "hex_error": None,
        "tts_voices": [],
        "microphone": None,
        "output": None,
        "input_error": None,
        "output_error": None,
        "audio_busy": False,
        "microphone_muted": False,
        "tts_rate": 0,
        "daemon_running": False,
        "inbox_pending": 0,
        "activity": read_state(),
    }
    try:
        result["microphone_muted"] = killswitch.MIC_STATE.is_muted()
    except Exception:
        result["microphone_muted"] = True
    try:
        result["tts_rate"] = killswitch.RATE_STATE.get()
    except Exception:
        result["tts_rate"] = 0
    try:
        result["daemon_running"] = daemon_running()
        result["inbox_pending"] = inbox_count()
    except Exception:
        pass
    try:
        result["model"] = resolve_model(None)
        result["language"] = resolve_language(None)
    except VoiceError as exc:
        result["config_error"] = str(exc)
    try:
        hex_exe = _find_hex()
        result["hex_cli"] = hex_exe
        try:
            proc = subprocess.run([hex_exe, "--version"], capture_output=True, timeout=5,
                                  stdin=subprocess.DEVNULL, creationflags=_create_no_window())
            version = (proc.stdout or proc.stderr).decode("utf-8", "replace").strip()
            if version:
                result["hex_version"] = version.splitlines()[0][:80]
        except Exception:
            pass
    except VoiceError as exc:
        result["hex_error"] = str(exc)
    result["tts_voices"] = _list_tts_voices()
    try:
        sd = _sd()
        try:
            mic = sd.query_devices(kind="input")
            result["microphone"] = {
                "name": str(mic.get("name", "")),
                "channels": int(mic.get("max_input_channels", 0)),
                "sample_rate": int(mic.get("default_samplerate", 0)),
            }
        except Exception as exc:
            result["input_error"] = str(exc)
        try:
            out = sd.query_devices(kind="output")
            result["output"] = {
                "name": str(out.get("name", "")),
                "channels": int(out.get("max_output_channels", 0)),
                "sample_rate": int(out.get("default_samplerate", 0)),
            }
        except Exception as exc:
            result["output_error"] = str(exc)
    except VoiceError as exc:
        result["input_error"] = str(exc)
        result["output_error"] = str(exc)
    try:
        result["audio_busy"] = audio_lock_busy()
    except Exception:
        result["audio_busy"] = False
    return result


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tts-worker", action="store_true")
    parser.add_argument("--tts-voices", action="store_true")
    parser.add_argument("--daemon", action="store_true")
    parser.add_argument("--voice", default="")
    parser.add_argument("--rate", type=int, default=0)
    args = parser.parse_args(argv)
    if args.tts_worker:
        raw = sys.stdin.buffer.read()
        text = raw.decode("utf-8", "replace")
        return _tts_worker_say(text, args.voice, args.rate)
    if args.tts_voices:
        return _tts_worker_voices()
    if args.daemon:
        return _daemon_loop()
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
