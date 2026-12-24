"""Local TTS orchestration: SAPI/Piper/Silero worker, rate, barge-in, audio lock."""
from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import control_state
import paths
import voice_backends
import voice_errors
import voice_store
import winproc

MAX_SPEAK_CHARS = 1500
AUDIO_MUTEX_NAME = "Local\\WinFrameVoiceAudio"
_BARGE_IN_SENTINEL = "__winframe_barge_in__"
_PREWARM_LOCK = threading.Lock()
_PREWARM_ACTIVE: set[tuple[str, str]] = set()
_PREWARM_DONE: set[tuple[str, str]] = set()


@contextlib.contextmanager
def audio_lock():
    """Hold the cross-process voice audio lock, refusing immediately when busy."""
    try:
        with winproc.named_mutex(AUDIO_MUTEX_NAME, wait_seconds=0.0):
            yield
    except winproc.MutexBusy as exc:
        raise voice_errors.VoiceError(
            "voice audio is already in use by another WinFrame session; "
            "wait for it to finish and try again"
        ) from exc


def audio_lock_busy() -> bool:
    """Return whether another voice operation currently owns the audio devices."""
    return winproc.mutex_held(AUDIO_MUTEX_NAME)


def _voice_script() -> str:
    return str(Path(__file__).with_name("voice.py"))


def tts_worker_say(text: str, voice: str, rate: int, backend: str = "sapi") -> int:
    """Run inside the helper process: speak using the selected local TTS backend.

    Windows SAPI speaks synchronously via COM; piper/silero synthesize a WAV
    through the optional local runtime and play it through sounddevice.
    """
    if backend != "sapi":
        try:
            voice_backends.synthesize_and_play(backend, text, voice, int(rate))
            return 0
        except Exception as exc:
            sys.stderr.write(f"{backend} speech failed: {exc}\n")
            return 1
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
                if ("russian" in description.casefold()
                        or language.strip().lower() in ("419", "0x419")):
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


def tts_worker_voices() -> int:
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


def _run_tts(text: str, voice: str, rate: int, stop_check=None,
             backend: str = "sapi") -> None:
    """Run one utterance, keeping Silero warm in this process when available."""
    reason = winproc.stop_reason(stop_check)
    if reason:
        raise voice_errors.VoiceAborted(reason)
    timeout = min(300.0, max(20.0, 15.0 + len(text) * 0.8))
    if backend == "silero" and voice_backends.silero_worker_available():
        voice_backends.synthesize_and_play_silero(
            text, voice, rate, stop_check=stop_check, timeout=timeout)
        return
    cmd = [sys.executable, _voice_script(), "--tts-worker",
           "--backend", backend, "--voice", voice, "--rate", str(rate)]
    rc, _out, err = winproc.run_monitored(
        cmd, timeout=timeout, stop_check=stop_check,
        input_bytes=text.encode("utf-8"))
    if rc != 0:
        detail = err.strip()[-300:] or f"exit code {rc}"
        label = {"sapi": "Windows SAPI", "piper": "Piper",
                 "silero": "Silero"}.get(backend, backend)
        raise voice_errors.VoiceError(f"{label} speech failed: {detail}")


def list_tts_voices() -> list[str]:
    """Return installed SAPI voice descriptions via a short helper process."""
    try:
        proc = subprocess.run(
            [sys.executable, _voice_script(), "--tts-voices"],
            capture_output=True, timeout=8, stdin=subprocess.DEVNULL,
            creationflags=winproc.create_no_window(),
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.decode("utf-8", "replace").splitlines()
            if line.strip()]


def _interrupt_requested(since: float) -> str | None:
    """Return the stop source when a manual or barge-in stop was requested after since."""
    try:
        data = json.loads(paths.SPEECH_INTERRUPT_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or float(data.get("at") or 0) < since:
            return None
        source = str(data.get("source") or "manual")
        return source if source in ("manual", "barge_in") else "manual"
    except (OSError, ValueError, TypeError):
        return None


def validate_speech_request(text: str, voice: str | None = None,
                             rate: int | None = None) -> tuple[str, str, int | None]:
    """Validate TTS input and return normalized (text, voice, rate or None).

    text must be non-empty, at most MAX_SPEAK_CHARS and contain no NUL; voice
    must be an empty or short single-line description; rate is None (use the
    persisted setting) or an integer -10..10. Raises VoiceError on invalid input.
    """
    normalized = (text or "").strip()
    if not normalized:
        raise voice_errors.VoiceError("text must not be empty")
    if len(normalized) > MAX_SPEAK_CHARS:
        raise voice_errors.VoiceError(
            f"text is too long ({len(normalized)} chars); maximum is {MAX_SPEAK_CHARS}")
    if "\x00" in normalized:
        raise voice_errors.VoiceError("text must not contain NUL characters")
    selected_voice = (voice or "").strip()
    if len(selected_voice) > 80 or any(c in selected_voice for c in "\r\n\x00"):
        raise voice_errors.VoiceError(
            "voice name must be a short single-line SAPI voice description")
    if rate is None:
        rate_value = None
    else:
        try:
            rate_value = int(rate)
        except (TypeError, ValueError) as exc:
            raise voice_errors.VoiceError(
                "rate must be an integer from -10 to 10") from exc
        if not -10 <= rate_value <= 10:
            raise voice_errors.VoiceError("rate must be an integer from -10 to 10")
    return normalized, selected_voice, rate_value


def resolve_selection(voice_override: str | None = None) -> tuple[str, str]:
    """Return effective (backend, voice), falling back to SAPI when unavailable.

    voice_override applies to the configured backend for one call: SAPI accepts
    a description fragment; Piper/Silero require an installed voice name. An
    unavailable configured backend or missing model falls back to SAPI.
    """
    config = control_state.TTS_CONFIG_STATE.get()
    backend = str(config.get("backend") or "sapi").strip().lower()
    voice = str(config.get("voice") or "").strip()
    if backend not in control_state.TTS_BACKENDS:
        backend, voice = "sapi", ""
    wanted = (voice_override or "").strip()
    if backend == "sapi":
        return "sapi", wanted or voice
    if not voice_backends.backend_ready(backend):
        return "sapi", ""
    if wanted:
        matched = voice_backends.match_voice(backend, wanted)
        if not matched:
            available = ", ".join(voice_backends.installed_voices(backend)) or "none"
            raise voice_errors.VoiceError(
                f"voice '{wanted}' is not installed for {backend}; available: {available}")
        voice = matched
    elif voice:
        matched = voice_backends.match_voice(backend, voice)
        voice = matched or voice_backends.default_voice(backend)
    else:
        voice = voice_backends.default_voice(backend)
    if not voice:
        return "sapi", ""
    return backend, voice


def prewarm_async() -> None:
    """Warm the configured Silero helper in the background without blocking speech.

    No-op for SAPI/Piper, unavailable files, or when this voice is already
    warming or warmed in the current process.
    """
    try:
        backend, voice = resolve_selection()
    except voice_errors.VoiceError:
        return
    if (backend != "silero" or not voice
            or not voice_backends.silero_worker_available()
            or not voice_backends.voice_ready(backend, voice)):
        return
    key = (backend, voice)
    with _PREWARM_LOCK:
        if key in _PREWARM_ACTIVE or key in _PREWARM_DONE:
            return
        _PREWARM_ACTIVE.add(key)

    def run() -> None:
        ok = False
        try:
            voice_backends.warmup_silero(voice)
            ok = True
        except Exception:
            pass
        finally:
            with _PREWARM_LOCK:
                _PREWARM_ACTIVE.discard(key)
                if ok:
                    _PREWARM_DONE.add(key)

    threading.Thread(target=run, name="voice-prewarm", daemon=True).start()


def set_selection(backend: str, voice: str = "") -> dict:
    """Validate and persist the active TTS backend/voice selection.

    Returns {"backend", "voice", "available_voices"}. Raises VoiceError when the
    backend is unknown or not installed, or the requested voice is unavailable.
    """
    name = (backend or "").strip().lower()
    if name not in control_state.TTS_BACKENDS:
        raise voice_errors.VoiceError(
            f"unknown TTS backend '{backend}'; choose sapi, piper or silero")
    wanted = (voice or "").strip()
    if name == "sapi":
        validate_speech_request("voice check", wanted, None)
        selected = wanted
        available = list_tts_voices()
    else:
        if not voice_backends.backend_ready(name):
            if name == "piper":
                raise voice_errors.VoiceError(
                    f"Piper is not installed; run {voice_backends.PIPER_INSTALL_HINT}")
            raise voice_errors.VoiceError(
                f"Silero is not installed; run {voice_backends.SILERO_INSTALL_HINT} "
                f"and accept its {voice_backends.SILERO_LICENSE} license")
        available = voice_backends.installed_voices(name)
        if wanted:
            selected = voice_backends.match_voice(name, wanted)
            if not selected:
                raise voice_errors.VoiceError(
                    f"voice '{wanted}' is not installed for {name}; available: "
                    f"{', '.join(available)}")
        else:
            selected = voice_backends.default_voice(name)
            if not selected:
                raise voice_errors.VoiceError(f"no installed voices for {name}")
    try:
        control_state.TTS_CONFIG_STATE.set(name, selected)
    except ValueError as exc:
        raise voice_errors.VoiceError(str(exc)) from exc
    return {"backend": name, "voice": selected,
            "available_voices": list(available)}


def speak(text: str, voice: str | None = None, rate: int | None = None,
          stop_check=None) -> None:
    """Speak text aloud through the active local TTS backend until finished.

    The configured backend is Windows SAPI, Piper or Silero (falling back to
    SAPI when optional files are missing). rate: integer -10..10 (0 normal;
    negative slower, positive faster) or None to use the persisted HUD rate.
    Raises VoiceError for invalid input, busy audio lock or synthesis failure;
    VoiceAborted on pause/close/HUD loss; VoiceInterrupted on barge-in/manual stop.
    """
    normalized, selected_voice, rate_value = validate_speech_request(
        text, voice, rate)
    if rate_value is None:
        rate_value = control_state.RATE_STATE.get()
    backend, effective_voice = resolve_selection(selected_voice or None)
    reason = winproc.stop_reason(stop_check)
    if reason:
        raise voice_errors.VoiceAborted(reason)
    with audio_lock():
        reason = winproc.stop_reason(stop_check)
        if reason:
            raise voice_errors.VoiceAborted(reason)
        try:
            paths.SPEECH_INTERRUPT_PATH.unlink()
        except OSError:
            pass
        started_at = time.time()

        def stop_or_barge() -> str | None:
            reason = winproc.stop_reason(stop_check)
            if reason:
                return reason
            source = _interrupt_requested(started_at)
            if source:
                return f"{_BARGE_IN_SENTINEL}:{source}"
            return None

        voice_store.write_activity("speaking", normalized[:100])
        try:
            try:
                if backend == "sapi":
                    _run_tts(normalized, effective_voice, rate_value, stop_or_barge)
                else:
                    _run_tts(normalized, effective_voice, rate_value, stop_or_barge,
                             backend=backend)
            except voice_errors.VoiceAborted as exc:
                prefix = f"{_BARGE_IN_SENTINEL}:"
                if exc.reason.startswith(prefix):
                    source = exc.reason[len(prefix):]
                    if source == "barge_in":
                        raise voice_errors.VoiceInterrupted(
                            "the user started speaking", source="barge_in") from None
                    raise voice_errors.VoiceInterrupted(
                        "speech was stopped by the user", source="manual") from None
                raise
        finally:
            voice_store.clear_activity()
            try:
                paths.SPEECH_INTERRUPT_PATH.unlink()
            except OSError:
                pass
