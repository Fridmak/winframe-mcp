"""Singleton background voice listener: continuous capture, barge-in, inbox queue."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import deque
from pathlib import Path

import control_state
import paths
import voice_audio
import voice_engine
import voice_errors
import voice_store
import voice_tts
import winproc

MAX_DAEMON_TRANSCRIBERS = 4
DAEMON_HIDDEN_EXIT_SECONDS = 180.0
BARGE_IN_SPEECH_SECONDS = 2.0
TENTATIVE_KEEP_SECONDS = 10.0
MAX_TENTATIVE_CAPTURES = 6
LIVE_PARTIAL_MIN_SECONDS = 0.4
FINAL_PARTIAL_LOCK_TIMEOUT_SECONDS = 20.0

DAEMON_MUTEX_NAME = "Local\\WinFrameVoiceDaemon"
DAEMON_LAUNCH_MUTEX_NAME = "Local\\WinFrameVoiceDaemonLaunch"

_TRANSCRIBE_SLOTS = threading.Semaphore(MAX_DAEMON_TRANSCRIBERS)
_PARTIAL_LOCK = threading.Lock()
_LIVE_LOCK = threading.Lock()
_LIVE_GENERATION = 0
_LAST_AMBIENT_HEARTBEAT = 0.0
TENTATIVE_CAPTURES: list[dict] = []

_VOICE_SOURCE_FILES = (
    "voice.py", "voice_daemon.py", "voice_audio.py", "voice_engine.py",
    "voice_tts.py", "voice_store.py", "voice_errors.py", "winproc.py",
    "control_state.py", "paths.py", "atomic_io.py",
)


def hud_visible() -> bool:
    """True when any WinFrame HUD window is currently visible on screen."""
    try:
        import ctypes
        from ctypes import wintypes
        import win32gui
    except Exception:
        return False
    found = False

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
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
        ctypes.windll.user32.EnumWindows(callback, 0)
    except Exception:
        return False
    return found


def daemon_running() -> bool:
    """Return whether the singleton background voice listener currently exists."""
    return winproc.mutex_held(DAEMON_MUTEX_NAME)


def code_mtime() -> float:
    """Newest mtime among voice modules; changes trigger a daemon restart."""
    base = Path(__file__).resolve().parent
    newest = 0.0
    for name in _VOICE_SOURCE_FILES:
        try:
            newest = max(newest, (base / name).stat().st_mtime)
        except OSError:
            pass
    return newest


def write_daemon_status() -> None:
    """Record this daemon's pid and voice-code stamp for upgrade detection."""
    voice_store.write_daemon_status({
        "pid": os.getpid(),
        "started_at": time.time(),
        "code_mtime": code_mtime(),
    })


def log_daemon(message: str) -> None:
    """Append one diagnostic line to the daemon log, rotating at 64 KiB."""
    try:
        log_path = paths.DAEMON_LOG_PATH
        if log_path.exists() and log_path.stat().st_size > 65536:
            log_path.unlink()
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%H:%M:%S')} pid={os.getpid()} {message}\n")
    except OSError:
        pass


def clear_daemon_status() -> None:
    """Remove this daemon's status marker if it is still present."""
    voice_store.clear_daemon_status(os.getpid())


def find_daemon_processes() -> list:
    """Find running voice.py --daemon processes (including the venv launcher pair)."""
    try:
        import psutil
    except Exception:
        return []
    found = []
    me = os.getpid()
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            args = [str(arg) for arg in (proc.info.get("cmdline") or [])]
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


def ensure_daemon() -> bool:
    """Start the detached background listener, replacing a stale code version."""
    try:
        with winproc.named_mutex(DAEMON_LAUNCH_MUTEX_NAME, wait_seconds=3.0):
            current_mtime = code_mtime()
            if daemon_running():
                status = voice_store.read_daemon_status()
                try:
                    status_mtime = float(status.get("code_mtime") or 0) if status else 0.0
                except (TypeError, ValueError):
                    status_mtime = 0.0
                if status and abs(status_mtime - current_mtime) < 1e-6:
                    return True
                stale = find_daemon_processes()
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
            script = Path(__file__).resolve().with_name("voice.py")
            subprocess.Popen(
                [sys.executable, str(script), "--daemon"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, close_fds=True,
                creationflags=winproc.create_no_window(),
            )
            return True
    except Exception:
        return False


def gate_reason() -> str | None:
    """Why capture must pause, excluding microphone mute."""
    if control_state.STATE.is_closed():
        return "access closed by the user"
    if control_state.STATE.is_paused():
        return "paused by the user"
    if not hud_visible():
        return "the HUD is not visible"
    return None


def control_reason() -> str | None:
    """Why the background listener must stop capturing now, or None if allowed."""
    if control_state.MIC_STATE.is_muted():
        return "microphone muted by the user"
    return gate_reason()


def capture_stop_reason() -> str | None:
    """Stop callback for ambient recording; also refreshes the HUD heartbeat."""
    global _LAST_AMBIENT_HEARTBEAT
    reason = control_reason()
    if reason:
        return reason
    if voice_tts.audio_lock_busy():
        return "assistant is speaking"
    now = time.monotonic()
    if now - _LAST_AMBIENT_HEARTBEAT >= 30.0:
        _LAST_AMBIENT_HEARTBEAT = now
        state = voice_store.read_activity()
        if state is None or state.get("mode") == "ambient":
            voice_store.write_activity("ambient")
    return None


def clear_ambient_state() -> None:
    """Clear the HUD voice marker only if it is the ambient listening marker."""
    state = voice_store.read_activity()
    if state and state.get("mode") == "ambient":
        voice_store.clear_activity()


def next_live_generation() -> int:
    """Start a new live-partial generation, invalidating older partial jobs."""
    global _LIVE_GENERATION
    with _LIVE_LOCK:
        _LIVE_GENERATION += 1
        return _LIVE_GENERATION


def live_generation_current(generation: int) -> bool:
    """Return whether generation still matches the active live capture."""
    with _LIVE_LOCK:
        return generation == _LIVE_GENERATION


def invalidate_live() -> None:
    """Invalidate outstanding partial jobs and clear the live transcript marker."""
    next_live_generation()
    voice_store.clear_live()


def _partial_transcribe_job(wav_path: Path, speech_started_at: float,
                            generation: int, truncated: bool = False) -> None:
    """Transcribe one live snapshot and publish partial text when still current."""
    try:
        if (not live_generation_current(generation)
                or control_state.MIC_STATE.is_muted() or gate_reason()):
            return
        model = voice_engine.resolve_model()
        language = voice_engine.resolve_language()
        text = voice_engine.transcribe_partial(str(wav_path), model, language)
        if (not text.strip() or not live_generation_current(generation)
                or control_state.MIC_STATE.is_muted() or gate_reason()):
            return
        live_text = f"… {text}" if truncated else text
        voice_store.write_live(live_text, speech_started_at)
        state = voice_store.read_activity()
        if state is None or state.get("mode") == "ambient":
            voice_store.write_activity("ambient", live_text)
    except Exception:
        pass
    finally:
        try:
            wav_path.unlink()
        except OSError:
            pass
        _PARTIAL_LOCK.release()


def queue_partial_snapshot(frames: list, speech_started_at: float,
                           generation: int) -> None:
    """Write the recent live-capture window and transcribe it in one slot."""
    block_seconds = voice_audio.BLOCK_FRAMES / voice_audio.SAMPLE_RATE
    if not frames or len(frames) * block_seconds < LIVE_PARTIAL_MIN_SECONDS:
        return
    if not _PARTIAL_LOCK.acquire(blocking=False):
        return
    trimmed = voice_audio.trim_partial_frames(frames)
    truncated = len(trimmed) < len(frames)
    wav_path: Path | None = None
    try:
        paths.VOICE_TMP_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix="partial-", suffix=".wav", dir=str(paths.VOICE_TMP_DIR))
        os.close(fd)
        wav_path = Path(tmp_name)
        voice_audio.write_wav(wav_path, trimmed, voice_audio.SAMPLE_RATE)
        threading.Thread(
            target=_partial_transcribe_job,
            args=(wav_path, speech_started_at, generation, truncated),
            name="voice-partial", daemon=True).start()
    except Exception:
        if wav_path is not None:
            try:
                wav_path.unlink()
            except OSError:
                pass
        _PARTIAL_LOCK.release()


def transcribe_job(wav_path: Path, started_at: float) -> None:
    """Transcribe one captured utterance and append it to the inbox if still allowed.

    Microphone mute does not discard speech captured before the user pressed
    mute; only pause/close/HUD loss cancels the transcription.
    """
    lock_held = False
    try:
        gate = gate_reason()
        if gate:
            log_daemon(f"final_transcribe_aborted gate={gate}")
            return
        if not _PARTIAL_LOCK.acquire(timeout=FINAL_PARTIAL_LOCK_TIMEOUT_SECONDS):
            log_daemon("final_transcribe_partial_lock_timeout")
            return
        lock_held = True
        gate = gate_reason()
        if gate:
            log_daemon(f"final_transcribe_aborted gate={gate}")
            return
        model = voice_engine.resolve_model()
        language = voice_engine.resolve_language()
        text = voice_engine.transcribe_fast(str(wav_path), model, language,
                                            stop_check=gate_reason)
        if not text.strip():
            log_daemon("final_transcribe_empty")
            return
        gate = gate_reason()
        if gate:
            log_daemon(f"final_transcribe_aborted_after gate={gate}")
            return
        voice_store.inbox_add(text, time.time() - started_at)
        log_daemon(f"final_transcribe_queued chars={len(text)}")
    except (voice_errors.VoiceAborted, voice_errors.NoSpeech,
            voice_errors.VoiceError) as exc:
        log_daemon(f"final_transcribe_failed {type(exc).__name__}: {exc}")
    except Exception as exc:
        log_daemon(f"final_transcribe_crashed {type(exc).__name__}: {exc}")
    finally:
        try:
            wav_path.unlink()
        except OSError:
            pass
        if lock_held:
            _PARTIAL_LOCK.release()
        _TRANSCRIBE_SLOTS.release()


def queue_capture_frames(frames: list, started_at: float) -> None:
    """Write captured frames to a temp WAV and start an async transcription job."""
    if not frames:
        return
    wav_path: Path | None = None
    try:
        paths.VOICE_TMP_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix="voice-", suffix=".wav", dir=str(paths.VOICE_TMP_DIR))
        os.close(fd)
        wav_path = Path(tmp_name)
        voice_audio.write_wav(wav_path, frames, voice_audio.SAMPLE_RATE)
    except Exception as exc:
        if wav_path is not None:
            try:
                wav_path.unlink()
            except OSError:
                pass
        log_daemon(f"queue_capture_wav_failed {type(exc).__name__}: {exc}")
        return
    if not _TRANSCRIBE_SLOTS.acquire(blocking=False):
        log_daemon("final_transcribe_slots_full")
        try:
            wav_path.unlink()
        except OSError:
            pass
        return
    threading.Thread(target=transcribe_job, args=(wav_path, started_at),
                     name="voice-transcribe", daemon=True).start()


def prune_tentative_captures() -> None:
    """Drop tentative fragments older than TENTATIVE_KEEP_SECONDS."""
    now = time.time()
    TENTATIVE_CAPTURES[:] = [
        item for item in TENTATIVE_CAPTURES
        if now - item["ended_at"] <= TENTATIVE_KEEP_SECONDS
    ][-MAX_TENTATIVE_CAPTURES:]


def store_tentative_capture(frames: list, started_at: float) -> None:
    """Remember a short speech fragment heard during TTS in case the user mutes."""
    if not frames:
        return
    TENTATIVE_CAPTURES.append({
        "frames": list(frames),
        "started_at": started_at,
        "ended_at": time.time(),
    })
    TENTATIVE_CAPTURES[:] = TENTATIVE_CAPTURES[-MAX_TENTATIVE_CAPTURES:]


def flush_tentative_captures() -> None:
    """Queue recent tentative fragments when the user mutes after speaking."""
    prune_tentative_captures()
    pending = list(TENTATIVE_CAPTURES)
    TENTATIVE_CAPTURES.clear()
    for item in pending:
        queue_capture_frames(item["frames"], item["started_at"])


def clear_tentative_captures() -> None:
    """Discard all tentative fragments."""
    TENTATIVE_CAPTURES.clear()


def barge_in_monitor() -> None:
    """While TTS plays, listen for ~2 s of user speech and stop playback.

    Speech captured after a barge-in is transcribed and queued once the user's
    utterance ends; live partial transcripts are published while it lasts so
    listening tools can keep waiting while the user is still talking. Short
    fragments are kept briefly as tentative captures so pressing microphone
    mute after them still delivers what was said.
    """
    if control_reason():
        return
    try:
        import numpy as np
        sd = voice_audio.open_sd()
    except Exception:
        return
    block_seconds = voice_audio.BLOCK_FRAMES / voice_audio.SAMPLE_RATE
    partial_interval_frames = max(
        1, int(round(voice_audio.PARTIAL_INTERVAL_SECONDS / block_seconds)))
    silence_seconds = voice_audio.endpoint_silence_seconds()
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
    next_partial_frames = 0
    generation = next_live_generation()
    voice_store.clear_live()

    def reset_live_generation() -> int:
        fresh = next_live_generation()
        voice_store.clear_live()
        return fresh

    try:
        with sd.InputStream(samplerate=voice_audio.SAMPLE_RATE, channels=1,
                            dtype="float32", blocksize=voice_audio.BLOCK_FRAMES) as stream:
            while True:
                reason = control_reason()
                if reason:
                    if reason == "microphone muted by the user":
                        if started and captured:
                            store_tentative_capture(captured, started_at)
                        flush_tentative_captures()
                    else:
                        clear_tentative_captures()
                    invalidate_live()
                    return
                if not interrupt_sent and not voice_tts.audio_lock_busy():
                    if started and captured:
                        store_tentative_capture(captured, started_at)
                    invalidate_live()
                    return
                data, _overflowed = stream.read(voice_audio.BLOCK_FRAMES)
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
                            next_partial_frames = len(captured) + partial_interval_frames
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
                        control_state.request_speech_interrupt("barge_in")
                    if (not interrupt_sent
                            and silence_frames * block_seconds >= silence_seconds):
                        # Too short to interrupt TTS; remember it briefly in case
                        # the user finishes and presses microphone mute.
                        store_tentative_capture(captured, started_at)
                        started = False
                        speech_run = 0
                        pre_roll.clear()
                        captured = []
                        speech_blocks = 0
                        silence_frames = 0
                        generation = reset_live_generation()
                        if not voice_tts.audio_lock_busy():
                            invalidate_live()
                            return
                        continue
                    if len(captured) >= next_partial_frames:
                        next_partial_frames = len(captured) + partial_interval_frames
                        queue_partial_snapshot(list(captured), started_at, generation)
                    if (interrupt_sent
                            and silence_frames * block_seconds >= silence_seconds):
                        break
    except Exception as exc:
        log_daemon(f"barge_in_error {type(exc).__name__}: {exc}")
        invalidate_live()
        return
    invalidate_live()
    if interrupt_sent and captured:
        log_daemon(f"barge_in_queue frames={len(captured)}")
        queue_capture_frames(captured, started_at)


def _run_daemon_loop() -> int:
    """Run the ambient capture loop while the caller holds the daemon mutex."""
    global _LAST_AMBIENT_HEARTBEAT
    write_daemon_status()
    hidden_since: float | None = None
    try:
        while True:
            now = time.monotonic()
            reason = control_reason()
            if reason:
                invalidate_live()
                prune_tentative_captures()
                if reason == "microphone muted by the user":
                    flush_tentative_captures()
                else:
                    clear_tentative_captures()
                clear_ambient_state()
                if hud_visible():
                    hidden_since = None
                else:
                    if hidden_since is None:
                        hidden_since = now
                    elif now - hidden_since >= DAEMON_HIDDEN_EXIT_SECONDS:
                        return 0
                time.sleep(0.12)
                continue
            if voice_tts.audio_lock_busy():
                clear_ambient_state()
                barge_in_monitor()
                prune_tentative_captures()
                if voice_tts.audio_lock_busy():
                    time.sleep(0.1)
                continue
            hidden_since = None
            voice_store.write_activity("ambient")
            _LAST_AMBIENT_HEARTBEAT = time.monotonic()
            try:
                paths.VOICE_TMP_DIR.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(
                    prefix="voice-", suffix=".wav", dir=str(paths.VOICE_TMP_DIR))
                os.close(fd)
            except OSError:
                time.sleep(0.5)
                continue
            wav_path = Path(tmp_name)
            started_at = time.time()
            generation = next_live_generation()
            voice_store.clear_live()

            def on_partial(frames, speech_started_at, _generation=generation):
                queue_partial_snapshot(frames, speech_started_at, _generation)

            try:
                voice_audio.record_wav(
                    wav_path, 3600.0, voice_audio.endpoint_silence_seconds(),
                    stop_check=capture_stop_reason, flush_on_mute=True,
                    on_partial=on_partial)
            except (voice_errors.MicMuted, voice_errors.VoiceAborted,
                    voice_errors.NoSpeech, voice_errors.VoiceError) as exc:
                invalidate_live()
                clear_ambient_state()
                try:
                    wav_path.unlink()
                except OSError:
                    pass
                if control_reason() or voice_tts.audio_lock_busy():
                    time.sleep(0.08)
                else:
                    log_daemon(f"capture_stopped {type(exc).__name__}: {exc}")
                continue
            except Exception as exc:
                invalidate_live()
                clear_ambient_state()
                try:
                    wav_path.unlink()
                except OSError:
                    pass
                log_daemon("capture_crashed: " + " | ".join(
                    traceback.format_exc(limit=4).strip().splitlines()))
                time.sleep(0.3)
                continue
            invalidate_live()
            clear_ambient_state()
            if not _TRANSCRIBE_SLOTS.acquire(blocking=False):
                try:
                    wav_path.unlink()
                except OSError:
                    pass
                continue
            threading.Thread(target=transcribe_job, args=(wav_path, started_at),
                             name="voice-transcribe", daemon=True).start()
    finally:
        clear_ambient_state()
        clear_daemon_status()


def daemon_loop() -> int:
    """Acquire the singleton daemon mutex and run the background listener."""
    try:
        with winproc.named_mutex(DAEMON_MUTEX_NAME, wait_seconds=0.0):
            return _run_daemon_loop()
    except winproc.MutexBusy:
        return 0
    except Exception:
        return 1
