"""Hex speech-to-text configuration and local transcription calls."""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

import voice_errors
import winproc

TRANSCRIBE_TIMEOUT_SECONDS = 60.0

_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")
_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$")


def _hex_settings() -> dict:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    path = Path(appdata) / "hex" / "settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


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
