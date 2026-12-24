"""Microphone capture and WAV encoding for the background voice listener."""
from __future__ import annotations

import math
import os
import time
import wave
from collections import deque
from pathlib import Path

import control_state
import voice_errors
import winproc

SAMPLE_RATE = 16000
BLOCK_FRAMES = 800  # 50 ms at 16 kHz
DEFAULT_SILENCE_SECONDS = 1.6
SILENCE_ENV = "WINFRAME_VOICE_SILENCE_SECONDS"
MIN_SILENCE_SECONDS = 0.4
MAX_SILENCE_SECONDS = 5.0
PARTIAL_INTERVAL_SECONDS = 1.0


def endpoint_silence_seconds() -> float:
    """Return trailing-silence seconds for natural pauses, honoring SILENCE_ENV."""
    raw = os.environ.get(SILENCE_ENV, "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = float("nan")
        if math.isfinite(value):
            return max(MIN_SILENCE_SECONDS, min(MAX_SILENCE_SECONDS, value))
    return DEFAULT_SILENCE_SECONDS


def open_sd():
    """Import and return sounddevice, raising a clear VoiceError when unavailable."""
    try:
        import sounddevice as sd
    except Exception as exc:
        raise voice_errors.VoiceError(
            "sounddevice is not installed; run install.ps1 (or uv pip install sounddevice) "
            "to enable microphone input"
        ) from exc
    return sd


def write_wav(path: Path, frames: list, sr: int = SAMPLE_RATE) -> None:
    """Write float32 mono audio frames to a 16-bit PCM WAV file."""
    import numpy as np
    samples = np.concatenate(frames) if frames else np.zeros(0, dtype=np.float32)
    samples = np.clip(samples, -1.0, 1.0)
    pcm = (samples * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sr)
        wav.writeframes(pcm.tobytes())


def record_wav(path: Path, timeout_seconds: float, silence_seconds: float,
               stop_check=None, flush_on_mute: bool = False,
               on_partial=None) -> None:
    """Record one utterance to a 16 kHz mono WAV, ending on trailing silence.

    Raises VoiceAborted if stop_check reports a reason, VoiceError on audio
    failure, NoSpeech when no speech starts within timeout_seconds, and MicMuted
    if microphone input is muted. With flush_on_mute=True, speech already
    captured when the user presses mute is still written to the WAV instead of
    being discarded (the microphone stream closes immediately either way).
    While speech is active, on_partial(frames_copy, speech_started_at) is called
    about once per PARTIAL_INTERVAL_SECONDS for best-effort live transcription;
    callback errors are ignored and never abort capture.
    """
    if control_state.MIC_STATE.is_muted():
        raise voice_errors.MicMuted()
    reason = winproc.stop_reason(stop_check)
    if reason:
        raise voice_errors.VoiceAborted(reason)
    sd = open_sd()
    try:
        import numpy as np
    except Exception as exc:
        raise voice_errors.VoiceError("numpy is required for microphone input") from exc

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
    speech_started_at = 0.0
    next_partial_frames = 0
    partial_interval_frames = max(1, int(round(PARTIAL_INTERVAL_SECONDS / block_seconds)))

    try:
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=1,
                            dtype="float32", blocksize=BLOCK_FRAMES) as stream:
            while True:
                if control_state.MIC_STATE.is_muted():
                    if flush_on_mute and started and captured:
                        break
                    raise voice_errors.MicMuted()
                reason = winproc.stop_reason(stop_check)
                if reason:
                    raise voice_errors.VoiceAborted(reason)
                data, _overflowed = stream.read(BLOCK_FRAMES)
                x = data[:, 0] if getattr(data, "ndim", 1) > 1 else data
                x = np.array(x, dtype=np.float32, copy=True).reshape(-1)
                rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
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
                            speech_started_at = time.time()
                            next_partial_frames = len(captured) + partial_interval_frames
                    else:
                        speech_run = 0
                        pre_roll.append(x)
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
                    if on_partial is not None and len(captured) >= next_partial_frames:
                        next_partial_frames = len(captured) + partial_interval_frames
                        try:
                            on_partial(list(captured), speech_started_at)
                        except Exception:
                            pass
                    if silence_frames * block_seconds >= silence_seconds:
                        break

                if elapsed >= timeout_seconds:
                    break
    except (voice_errors.VoiceAborted, voice_errors.MicMuted):
        raise
    except voice_errors.VoiceError:
        raise
    except Exception as exc:
        raise voice_errors.VoiceError(
            f"microphone capture failed: {type(exc).__name__}: {exc}") from exc

    if not started or not captured:
        raise voice_errors.NoSpeech()
    write_wav(path, captured, SAMPLE_RATE)
