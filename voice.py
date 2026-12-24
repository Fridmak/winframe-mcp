"""WinFrame local voice facade and CLI entrypoint.

Responsibilities are split into focused modules:
- ``voice_errors`` - public exception hierarchy
- ``voice_store`` - activity marker, inbox queue, daemon status, temp cleanup
- ``voice_audio`` - microphone capture and WAV encoding
- ``voice_engine`` - Hex model/language resolution and local transcription
- ``voice_tts`` - Windows SAPI speech with rate and barge-in interrupts
- ``voice_daemon`` - singleton background listener and queue producer

The CLI is dispatched here for the helper/daemon processes:
``voice.py --tts-worker``, ``--tts-voices``, ``--speech-worker``, ``--daemon``.
"""
from __future__ import annotations

import argparse
import math
import subprocess
import sys
import time

import control_state
import voice_audio
import voice_backends
import voice_daemon
import voice_engine
import voice_errors
import voice_speech
import voice_store
import voice_tts
import winproc

DEFAULT_LISTEN_SECONDS = 20.0
MIN_LISTEN_SECONDS = 3.0
MAX_LISTEN_SECONDS = 120.0
MAX_INBOX_WAIT_SECONDS = 120.0
MUTED_FLUSH_GRACE_SECONDS = 2.5
FINAL_TRANSCRIPT_GRACE_SECONDS = 15.0


def cleanup_temp(max_age_seconds: float = 3600.0) -> None:
    """Delete temporary voice recordings older than max_age_seconds."""
    voice_store.cleanup_temp(max_age_seconds)


def cleanup_startup() -> None:
    """Remove abandoned voice markers/stale WAVs without racing active audio."""
    try:
        if (not voice_tts.audio_lock_busy()
                and not voice_daemon.daemon_running()):
            voice_store.clear_activity()
            voice_store.clear_live()
        if not voice_speech.worker_running():
            voice_speech.clear_queue()
    except Exception:
        pass
    voice_store.cleanup_temp()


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
        raise voice_errors.VoiceError(
            "timeout_seconds must be a number from 0 to 120") from exc
    if not math.isfinite(timeout) or not 0.0 <= timeout <= MAX_INBOX_WAIT_SECONDS:
        raise voice_errors.VoiceError(
            f"timeout_seconds must be between 0 and {MAX_INBOX_WAIT_SECONDS:g}")
    deadline = time.monotonic() + timeout
    muted_deadline: float | None = None
    while True:
        messages = voice_store.inbox_pop(consume=consume, all_messages=True)
        if messages:
            return messages
        now = time.monotonic()
        muted = control_state.MIC_STATE.is_muted()
        if timeout <= 0 and not muted:
            return []
        reason = winproc.stop_reason(stop_check)
        if reason:
            raise voice_errors.VoiceAborted(reason)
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


def _wait_for_message(timeout_seconds: float, stop_check=None,
                      min_created_at: float | None = None) -> dict | None:
    """Wait for and consume one inbox message dict, or return None at the deadline.

    The silence timeout is extended while a fresh live partial shows the user is
    still speaking, and for FINAL_TRANSCRIPT_GRACE_SECONDS after speech ends so
    a long utterance does not time out just before its final transcript queues.
    """
    deadline = time.monotonic() + timeout_seconds
    muted_deadline: float | None = None
    last_live_at: float | None = None
    while True:
        reason = winproc.stop_reason(stop_check)
        if reason:
            raise voice_errors.VoiceAborted(reason)
        messages = voice_store.inbox_pop(
            consume=True, all_messages=False, min_created_at=min_created_at)
        if messages:
            return messages[0]
        now = time.monotonic()
        live_active = voice_store.read_live() is not None
        if live_active:
            last_live_at = now
        if control_state.MIC_STATE.is_muted():
            if muted_deadline is None:
                muted_deadline = min(deadline, now + MUTED_FLUSH_GRACE_SECONDS)
            if now >= muted_deadline:
                raise voice_errors.MicMuted()
        else:
            muted_deadline = None
        if now >= deadline:
            if live_active:
                deadline = now + 0.5
            elif (last_live_at is not None
                  and now - last_live_at < FINAL_TRANSCRIPT_GRACE_SECONDS):
                deadline = now + 0.25
            else:
                return None
        time.sleep(0.05)


def validate_listen_timeout(timeout_seconds: float) -> float:
    """Validate a listen timeout in seconds and return it as a float (3..120).

    Raises VoiceError when the value is not numeric, non-finite, or outside
    MIN_LISTEN_SECONDS..MAX_LISTEN_SECONDS.
    """
    try:
        timeout = float(timeout_seconds)
    except (TypeError, ValueError) as exc:
        raise voice_errors.VoiceError(
            f"timeout_seconds must be a number from {MIN_LISTEN_SECONDS:g} "
            f"to {MAX_LISTEN_SECONDS:g}") from exc
    if (not math.isfinite(timeout)
            or not MIN_LISTEN_SECONDS <= timeout <= MAX_LISTEN_SECONDS):
        raise voice_errors.VoiceError(
            f"timeout_seconds must be between {MIN_LISTEN_SECONDS:g} "
            f"and {MAX_LISTEN_SECONDS:g}")
    return timeout


def listen_message(timeout_seconds: float = DEFAULT_LISTEN_SECONDS, stop_check=None,
                   min_created_at: float | None = None) -> dict:
    """Return the next captured utterance message dict from the background listener.

    timeout_seconds is the total wait when no queued utterance is available
    (3..120, default 20). The returned dict contains text, created_at, duration
    and id. min_created_at ignores older queued messages (voice_ask/voice_listen
    use it to wait for fresh speech). Raises NoSpeech on timeout, VoiceAborted
    if stop_check reports pause/close/HUD loss, MicMuted when muted with no
    queued or just-captured speech after a short flush grace, and VoiceError on
    invalid input.
    """
    timeout = validate_listen_timeout(timeout_seconds)
    reason = winproc.stop_reason(stop_check)
    if reason:
        raise voice_errors.VoiceAborted(reason)
    voice_daemon.ensure_daemon()
    message = _wait_for_message(timeout, stop_check, min_created_at)
    if message is None:
        raise voice_errors.NoSpeech()
    return message


def listen(timeout_seconds: float = DEFAULT_LISTEN_SECONDS, stop_check=None,
           min_created_at: float | None = None) -> str:
    """Return only the transcript text from listen_message (compatibility helper)."""
    return str(listen_message(timeout_seconds, stop_check, min_created_at)["text"])


def status() -> dict:
    """Return a JSON-serializable snapshot of local voice configuration and devices."""
    config = control_state.TTS_CONFIG_STATE.get()
    try:
        active_backend, active_voice = voice_tts.resolve_selection()
    except Exception:
        active_backend, active_voice = "sapi", ""
    backend_labels = {
        "sapi": "Windows SAPI",
        "piper": "Piper local neural TTS",
        "silero": "Silero local neural TTS",
    }
    result: dict = {
        "tts_backend": backend_labels.get(active_backend, active_backend),
        "tts_backend_active": active_backend,
        "tts_backend_configured": config["backend"],
        "tts_voice": active_voice,
        "stt_backend": "Hex local transcription",
        "model": None,
        "language": None,
        "hex_cli": None,
        "hex_version": None,
        "hex_error": None,
        "tts_voices": [],
        "tts_backends": {},
        "microphone": None,
        "output": None,
        "input_error": None,
        "output_error": None,
        "audio_busy": False,
        "microphone_muted": False,
        "tts_rate": 0,
        "daemon_running": False,
        "inbox_pending": 0,
        "speech_queue_pending": 0,
        "speech_worker_running": False,
        "activity": voice_store.read_activity(),
        "live": voice_store.read_live(),
    }
    try:
        result["microphone_muted"] = control_state.MIC_STATE.is_muted()
    except Exception:
        result["microphone_muted"] = True
    try:
        result["tts_rate"] = control_state.RATE_STATE.get()
    except Exception:
        result["tts_rate"] = 0
    try:
        result["daemon_running"] = voice_daemon.daemon_running()
        result["inbox_pending"] = voice_store.inbox_count()
        result["speech_queue_pending"] = voice_speech.queue_count()
        result["speech_worker_running"] = voice_speech.worker_running()
    except Exception:
        pass
    try:
        result["model"] = voice_engine.resolve_model(None)
        result["language"] = voice_engine.resolve_language(None)
    except voice_errors.VoiceError as exc:
        result["config_error"] = str(exc)
    try:
        hex_exe = voice_engine.find_hex()
        result["hex_cli"] = hex_exe
        try:
            proc = subprocess.run(
                [hex_exe, "--version"], capture_output=True, timeout=5,
                stdin=subprocess.DEVNULL,
                creationflags=winproc.create_no_window())
            version = (proc.stdout or proc.stderr).decode("utf-8", "replace").strip()
            if version:
                result["hex_version"] = version.splitlines()[0][:80]
        except Exception:
            pass
    except voice_errors.VoiceError as exc:
        result["hex_error"] = str(exc)
    sapi_voices = voice_tts.list_tts_voices()
    if active_backend == "sapi":
        result["tts_voices"] = sapi_voices
    else:
        result["tts_voices"] = voice_backends.installed_voices(active_backend)
    try:
        result["tts_backends"] = voice_backends.describe_backends(
            sapi_voices=sapi_voices)
    except Exception:
        result["tts_backends"] = {}
    try:
        sd = voice_audio.open_sd()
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
    except voice_errors.VoiceError as exc:
        result["input_error"] = str(exc)
        result["output_error"] = str(exc)
    try:
        result["audio_busy"] = voice_tts.audio_lock_busy()
    except Exception:
        result["audio_busy"] = False
    return result


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tts-worker", action="store_true")
    parser.add_argument("--tts-voices", action="store_true")
    parser.add_argument("--speech-worker", action="store_true")
    parser.add_argument("--daemon", action="store_true")
    parser.add_argument("--backend", default="sapi")
    parser.add_argument("--voice", default="")
    parser.add_argument("--rate", type=int, default=0)
    args = parser.parse_args(argv)
    if args.tts_worker:
        text = sys.stdin.buffer.read().decode("utf-8", "replace")
        return voice_tts.tts_worker_say(text, args.voice, args.rate, args.backend)
    if args.tts_voices:
        return voice_tts.tts_worker_voices()
    if args.speech_worker:
        return voice_speech.speech_worker_loop()
    if args.daemon:
        return voice_daemon.daemon_loop()
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
