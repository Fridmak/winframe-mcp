"""Hex speech-to-text configuration and local transcription calls."""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import voice_errors
import winproc

TRANSCRIBE_TIMEOUT_SECONDS = 60.0
LOCAL_API_TIMEOUT_SECONDS = 4.0
LOCAL_TRANSCRIBE_TIMEOUT_SECONDS = 20.0
LOCAL_API_BUSY_RETRIES = 8
CLI_BUSY_RETRIES = 4
TRANSCRIBE_BUSY_RETRY_SECONDS = 0.3

_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")
_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$")


def _hex_settings() -> dict:
    try:
        data = json.loads((_hex_data_dir() / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _hex_data_dir() -> Path:
    override = os.environ.get("HEX_APPLICATION_SUPPORT_DIR", "").strip()
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "hex"


def local_api_info() -> dict | None:
    """Return Hex local API port/token discovery data, or None when unavailable."""
    try:
        data = json.loads((_hex_data_dir() / "local-api.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        port = int(data["port"])
        token = str(data["token"])
    except (KeyError, TypeError, ValueError):
        return None
    if port <= 0 or not token:
        return None
    return {"port": port, "token": token}


def _validate_model(value: str | None) -> str:
    text = (value or "").strip()
    if not text or not _MODEL_RE.fullmatch(text):
        raise voice_errors.VoiceError(
            "model must be a Hex model id such as gigaam_v3 or whisper_large_v3_turbo"
        )
    return text


def _validate_language(value: str | None) -> str:
    text = (value or "").strip()
    if not text or not _LANGUAGE_RE.fullmatch(text):
        raise voice_errors.VoiceError("language must be a BCP-47 code such as ru or en")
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
        except voice_errors.VoiceError:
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
        except voice_errors.VoiceError:
            pass
    return "ru"


def find_hex() -> str:
    """Locate the Hex CLI executable, or raise VoiceError with setup instructions."""
    env = os.environ.get("WINFRAME_HEX", "").strip()
    if env:
        candidate = Path(env)
        if candidate.is_file():
            return str(candidate)
        raise voice_errors.VoiceError("WINFRAME_HEX does not point to a hex executable")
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
    raise voice_errors.VoiceError(
        "Hex is not installed or not on PATH; install Hex from https://anoma.ly/hex/windows "
        "and run it once to download a speech model (or set WINFRAME_HEX)"
    )


def transcribe_local_api(wav_bytes: bytes, model: str, language: str,
                         timeout: float = LOCAL_TRANSCRIBE_TIMEOUT_SECONDS) -> str:
    """Transcribe WAV bytes through the running Hex local API.

    Raises VoiceError when Hex is not running or rejects the request and
    NoSpeech when the transcript is empty. The bearer token is read from the
    owner-only local-api.json and is never logged.
    """
    info = local_api_info()
    if info is None:
        raise voice_errors.VoiceError("Hex local API is not available")
    query = urllib.parse.urlencode({"model": model, "language": language})
    request = urllib.request.Request(
        f"http://127.0.0.1:{info['port']}/transcriptions?{query}",
        data=wav_bytes,
        headers={
            "Authorization": f"Bearer {info['token']}",
            "Content-Type": "audio/wav",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[-200:]
        raise voice_errors.VoiceError(
            f"Hex local API transcription failed (HTTP {exc.code}): {detail}"
        ) from exc
    except Exception as exc:
        raise voice_errors.VoiceError(
            f"Hex local API transcription failed: {type(exc).__name__}: {exc}"
        ) from exc
    try:
        data = json.loads(payload)
    except ValueError as exc:
        raise voice_errors.VoiceError("Hex local API returned invalid JSON") from exc
    text = str(data.get("transcript") or "").strip() if isinstance(data, dict) else ""
    if not text:
        raise voice_errors.NoSpeech()
    return text


def transcribe(wav_path: str, model: str, language: str, stop_check=None) -> str:
    """Transcribe a WAV file with the installed Hex CLI using the local model.

    Returns the trimmed transcript. Raises VoiceError on Hex failure and
    NoSpeech when Hex returns empty output.
    """
    hex_exe = find_hex()
    cmd = [hex_exe, "transcribe", wav_path, "--model", model, "--language", language]
    rc, out, err = winproc.run_monitored(
        cmd, timeout=TRANSCRIBE_TIMEOUT_SECONDS, stop_check=stop_check)
    if rc != 0:
        detail = (err.strip() or out.strip())[-400:] or f"exit code {rc}"
        raise voice_errors.VoiceError(
            f"Hex transcription failed (exit {rc}): {detail}. "
            "Make sure Hex is installed, the selected model is downloaded, and "
            "the model/language match (see Hex model list)."
        )
    text = out.strip()
    if not text:
        raise voice_errors.NoSpeech()
    return text


def _hex_busy_error(exc: Exception) -> bool:
    """Return whether a Hex error means another transcription occupies the engine."""
    text = str(exc).casefold()
    return any(token in text for token in (
        "busy", "queue-full", "queue full", "another transcription",
        "model-not-ready", "429", "transcription-in-progress"))


def transcribe_fast(wav_path: str, model: str, language: str, stop_check=None) -> str:
    """Transcribe via the local API (retrying busy) with CLI busy-retry fallback.

    Use for final utterances where low latency matters and partial snapshots
    may still be finishing. Raises VoiceError, VoiceAborted or NoSpeech with
    the same contract as transcribe.
    """
    reason = winproc.stop_reason(stop_check)
    if reason:
        raise voice_errors.VoiceAborted(reason)
    wav_bytes = Path(wav_path).read_bytes()
    for attempt in range(LOCAL_API_BUSY_RETRIES + 1):
        reason = winproc.stop_reason(stop_check)
        if reason:
            raise voice_errors.VoiceAborted(reason)
        try:
            text = transcribe_local_api(wav_bytes, model, language)
            reason = winproc.stop_reason(stop_check)
            if reason:
                raise voice_errors.VoiceAborted(reason)
            return text
        except voice_errors.NoSpeech:
            raise
        except Exception as exc:
            if (_hex_busy_error(exc)
                    and attempt < LOCAL_API_BUSY_RETRIES):
                time.sleep(TRANSCRIBE_BUSY_RETRY_SECONDS)
                continue
            break
    for attempt in range(CLI_BUSY_RETRIES + 1):
        reason = winproc.stop_reason(stop_check)
        if reason:
            raise voice_errors.VoiceAborted(reason)
        try:
            return transcribe(wav_path, model, language, stop_check=stop_check)
        except voice_errors.NoSpeech:
            raise
        except voice_errors.VoiceError as exc:
            if _hex_busy_error(exc) and attempt < CLI_BUSY_RETRIES:
                time.sleep(TRANSCRIBE_BUSY_RETRY_SECONDS)
                continue
            raise


def transcribe_partial(wav_path: str, model: str, language: str) -> str:
    """Return a best-effort transcript of in-progress speech, or an empty string.

    Prefers the local API and falls back to the CLI; failures and silence are
    swallowed because partial text is advisory and must never disrupt capture.
    """
    try:
        wav_bytes = Path(wav_path).read_bytes()
        return transcribe_local_api(wav_bytes, model, language)
    except voice_errors.NoSpeech:
        return ""
    except Exception:
        try:
            return transcribe(wav_path, model, language)
        except Exception:
            return ""
