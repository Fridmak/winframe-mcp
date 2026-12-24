"""Optional local neural TTS backends (Piper, Silero) installed on demand.

Heavy runtimes and voice models live under ``paths.TTS_DIR`` and are installed
by ``scripts/install_voice.py``; Windows SAPI remains the built-in default.
Silero runs through a persistent helper process so the ONNX engine stays warm
across utterances; Piper keeps the one-shot ``piper_tts`` invocation.
"""
from __future__ import annotations

import collections
import json
import os
import queue
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

import paths
import voice_errors
import winproc

SYNTH_WORKER_SCRIPT = Path(__file__).with_name("voice_synth_worker.py")

PIPER_DEFAULT_VOICE = "dmitri"
PIPER_VOICES = ("dmitri", "denis", "irina", "natasha", "ruslan")
SILERO_MODEL_VERSION = "v5_6_ru"
SILERO_DEFAULT_VOICE = "baya"
SILERO_VOICES = ("baya", "xenia", "aidar", "eugene", "kseniya")
PIPER_LICENSE = "Piper runtime GPL-3.0; denis/dmitri voices CC0"
SILERO_LICENSE = "CC BY-NC-SA 4.0 (non-commercial)"
SILERO_INSTALL_HINT = (
    "scripts/install_voice.py --voice silero-baya --accept-license")
PIPER_INSTALL_HINT = "scripts/install_voice.py --voice piper-dmitri"
SYNTH_TIMEOUT_SECONDS = 180.0


def tts_root() -> Path:
    """Return the root directory for optional TTS runtimes and models."""
    return paths.TTS_DIR


def venv_dir() -> Path:
    """Return the isolated TTS runtime virtual environment directory."""
    return tts_root() / "venv"


def venv_python() -> Path:
    """Return the Python executable inside the isolated TTS runtime."""
    return venv_dir() / "Scripts" / "python.exe"


def silero_executable() -> Path:
    """Return the silero-onnx CLI executable inside the TTS runtime."""
    return venv_dir() / "Scripts" / "silero-onnx.exe"


def piper_model_path(voice: str) -> Path:
    """Return the ONNX model path for a Piper voice name."""
    return tts_root() / "models" / "piper" / f"ru_RU-{voice}-medium.onnx"


def piper_config_path(voice: str) -> Path:
    """Return the JSON config path paired with a Piper voice model."""
    return Path(str(piper_model_path(voice)) + ".json")


def silero_model_dir() -> Path:
    """Return the ONNX bundle directory for the Silero Russian checkpoint."""
    return tts_root() / "models" / "silero" / SILERO_MODEL_VERSION


def silero_bundle_ready() -> bool:
    """Return whether all required Silero v5_6_ru ONNX bundle files exist."""
    directory = silero_model_dir()
    required = (
        "acoustic_v5_6_ru.onnx",
        "vocoder_v5_6_ru.onnx",
        "dur_predictor_v5_6_ru.onnx",
        "pitch_predictor_v5_6_ru.onnx",
        "ngram_core.onnx",
        "silero_stress.onnx",
    )
    return directory.is_dir() and all((directory / name).is_file() for name in required)


def installed_piper_voices() -> list[str]:
    """Return Piper voice names whose model and config are installed."""
    return [
        voice for voice in PIPER_VOICES
        if piper_model_path(voice).is_file() and piper_config_path(voice).is_file()
    ]


def installed_silero_voices() -> list[str]:
    """Return Silero voice names when the Russian ONNX bundle is installed."""
    return list(SILERO_VOICES) if silero_bundle_ready() else []


def installed_voices(backend: str) -> list[str]:
    """Return installed voice names for a backend (SAPI lists system voices)."""
    if backend == "sapi":
        import voice_tts

        return voice_tts.list_tts_voices()
    if backend == "piper":
        return installed_piper_voices() if venv_python().is_file() else []
    if backend == "silero":
        return installed_silero_voices() if silero_executable().is_file() else []
    return []


def backend_ready(backend: str) -> bool:
    """Return whether a backend can synthesize speech with the installed files."""
    if backend == "sapi":
        return True
    if backend == "piper":
        return venv_python().is_file() and bool(installed_piper_voices())
    if backend == "silero":
        return silero_executable().is_file() and silero_bundle_ready()
    return False


def voice_ready(backend: str, voice: str) -> bool:
    """Return whether a specific voice can be used with the given backend."""
    if backend == "sapi":
        return True
    if backend == "piper":
        return venv_python().is_file() and voice in installed_piper_voices()
    if backend == "silero":
        return silero_executable().is_file() and voice in installed_silero_voices()
    return False


def default_voice(backend: str) -> str:
    """Return the preferred installed voice for a non-SAPI backend, or an empty string."""
    if backend == "piper":
        installed = installed_piper_voices()
        if PIPER_DEFAULT_VOICE in installed:
            return PIPER_DEFAULT_VOICE
        return installed[0] if installed else ""
    if backend == "silero":
        installed = installed_silero_voices()
        if SILERO_DEFAULT_VOICE in installed:
            return SILERO_DEFAULT_VOICE
        return installed[0] if installed else ""
    return ""


def match_voice(backend: str, wanted: str) -> str:
    """Resolve a case-insensitive voice name or fragment against installed voices.

    Returns the canonical installed voice name, or an empty string when no
    installed voice matches.
    """
    text = (wanted or "").strip().casefold()
    if not text:
        return default_voice(backend)
    voices = installed_voices(backend)
    for voice in voices:
        if voice.casefold() == text:
            return voice
    matches = [voice for voice in voices if text in voice.casefold()]
    return matches[0] if len(matches) == 1 else ""


def describe_backends(sapi_voices: list[str] | None = None) -> dict:
    """Return availability, voices, license and install hint for every backend."""
    if sapi_voices is None:
        try:
            sapi_voices = installed_voices("sapi")
        except Exception:
            sapi_voices = []
    return {
        "sapi": {
            "available": True,
            "voices": list(sapi_voices),
            "license": "Windows built-in SAPI",
            "install": "",
        },
        "piper": {
            "available": backend_ready("piper"),
            "voices": installed_piper_voices() if venv_python().is_file() else [],
            "license": PIPER_LICENSE,
            "install": PIPER_INSTALL_HINT,
        },
        "silero": {
            "available": backend_ready("silero"),
            "voices": installed_silero_voices() if silero_executable().is_file() else [],
            "license": SILERO_LICENSE,
            "install": SILERO_INSTALL_HINT,
        },
    }


def _piper_length_scale(rate: int) -> float:
    """Map the persisted -10..10 speech rate to a Piper phoneme length scale."""
    clamped = max(-10, min(10, int(rate)))
    return max(0.55, min(1.6, 1.0 - clamped * 0.04))


def _silero_rate_word(rate: int) -> str | None:
    """Map the persisted -10..10 speech rate to an SSML prosody rate keyword."""
    clamped = max(-10, min(10, int(rate)))
    if clamped <= -6:
        return "x-slow"
    if clamped <= -2:
        return "slow"
    if clamped < 2:
        return None
    if clamped < 6:
        return "fast"
    return "x-fast"


def _silero_input(text: str, rate: int) -> tuple[str, bool]:
    """Return the Silero text input and whether it is SSML for the given rate."""
    rate_word = _silero_rate_word(rate)
    if rate_word:
        return (f"<speak><prosody rate='{rate_word}'>"
                f"{xml_escape(text)}</prosody></speak>"), True
    return text, False


def _run_synthesis(cmd: list[str], backend: str, out_wav: Path,
                   env: dict | None = None) -> None:
    """Run a synthesis command and raise VoiceError on failure or missing WAV."""
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=SYNTH_TIMEOUT_SECONDS, env=env,
                              creationflags=winproc.create_no_window())
    except subprocess.TimeoutExpired as exc:
        raise voice_errors.VoiceError(
            f"{backend} synthesis timed out after {SYNTH_TIMEOUT_SECONDS:g} s") from exc
    except OSError as exc:
        raise voice_errors.VoiceError(
            f"{backend} synthesis failed to start: {exc}") from exc
    if proc.returncode != 0 or not out_wav.is_file():
        detail = proc.stderr.decode("utf-8", "replace").strip()[-300:]
        raise voice_errors.VoiceError(
            f"{backend} synthesis failed: {detail or f'exit code {proc.returncode}'}")


def synthesize_piper(text: str, voice: str, rate: int, out_wav: Path) -> None:
    """Synthesize text to a WAV file with an installed Piper voice."""
    if not voice_ready("piper", voice):
        raise voice_errors.VoiceError(
            f"Piper voice '{voice}' is not installed; run {PIPER_INSTALL_HINT}")
    text_path = out_wav.with_suffix(".txt")
    text_path.write_text(text, encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [
        str(venv_python()), "-m", "piper_tts",
        "--model", str(piper_model_path(voice)),
        "--input_file", str(text_path),
        "--output_file", str(out_wav),
        "--length_scale", f"{_piper_length_scale(rate):.3f}",
    ]
    try:
        _run_synthesis(cmd, "Piper", out_wav, env=env)
    finally:
        try:
            text_path.unlink()
        except OSError:
            pass


def synthesize_silero(text: str, voice: str, rate: int, out_wav: Path) -> None:
    """Synthesize text to a WAV file with the installed Silero Russian voice."""
    if not voice_ready("silero", voice):
        raise voice_errors.VoiceError(
            f"Silero voice '{voice}' is not installed; run {SILERO_INSTALL_HINT}")
    cmd = [
        str(silero_executable()),
        "--model-version", SILERO_MODEL_VERSION,
        "--models-dir", str(silero_model_dir()),
        "--speaker", voice,
    ]
    payload, ssml = _silero_input(text, rate)
    if ssml:
        cmd.extend(["--ssml", payload])
    else:
        cmd.append(payload)
    cmd.extend(["-o", str(out_wav)])
    _run_synthesis(cmd, "Silero", out_wav)


SYNTH_WORKER_POLL_SECONDS = 0.05
SYNTH_STOP_GRACE_SECONDS = 1.0


class _SileroWorkerClient:
    """Keep one isolated Silero helper process warm for sequential synthesis."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue | None = None
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=20)
        self._diag_lock = threading.Lock()

    @staticmethod
    def _pump_stdout(stream, lines: queue.Queue) -> None:
        """Forward worker stdout lines into a queue and enqueue None at EOF."""
        try:
            for line in iter(stream.readline, b""):
                lines.put(line)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass
            lines.put(None)

    @staticmethod
    def _pump_stderr(stream, tail: collections.deque,
                     lock: threading.Lock) -> None:
        """Keep the latest worker stderr lines for error diagnostics."""
        try:
            for line in iter(stream.readline, b""):
                text = line.decode("utf-8", "replace").strip()
                if text:
                    with lock:
                        tail.append(text[:300])
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _diagnostics_unlocked(self) -> str:
        """Return a short diagnostic tail from the current worker stderr."""
        with self._diag_lock:
            lines = list(self._stderr_tail)
        return " | ".join(lines[-3:])

    def _start_unlocked(self) -> None:
        """Start the persistent helper with the optional TTS Python runtime."""
        python = venv_python()
        if not python.is_file():
            raise voice_errors.VoiceError(
                f"Silero synthesis failed: TTS runtime is missing ({python})")
        script = SYNTH_WORKER_SCRIPT
        if not script.is_file():
            raise voice_errors.VoiceError(
                f"Silero synthesis failed: helper script is missing ({script})")
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.Popen(
                [str(python), str(script)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=env,
                creationflags=winproc.create_no_window(),
            )
        except OSError as exc:
            raise voice_errors.VoiceError(
                f"Silero synthesis failed to start: {exc}") from exc
        lines: queue.Queue = queue.Queue()
        tail: collections.deque[str] = collections.deque(maxlen=20)
        diag_lock = threading.Lock()
        self._proc = proc
        self._lines = lines
        self._stderr_tail = tail
        self._diag_lock = diag_lock
        threading.Thread(target=self._pump_stdout, args=(proc.stdout, lines),
                         name="silero-stdout", daemon=True).start()
        threading.Thread(target=self._pump_stderr,
                         args=(proc.stderr, tail, diag_lock),
                         name="silero-stderr", daemon=True).start()

    def _stop_unlocked(self) -> None:
        """Terminate the helper process and drop its pipes."""
        proc = self._proc
        self._proc = None
        self._lines = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        winproc.terminate_process(proc)

    def shutdown(self) -> None:
        """Terminate the helper process, if running, and release its pipes."""
        with self._lock:
            self._stop_unlocked()

    def request(self, payload: dict, stop_check=None,
                timeout: float = SYNTH_TIMEOUT_SECONDS) -> dict:
        """Send one JSON request to the warm helper and wait for its response.

        Serializes requests across threads. Raises VoiceAborted when stop_check
        reports a reason (terminating the helper mid-request), and VoiceError on
        timeout, helper failure or an error response.
        """
        reason = winproc.stop_reason(stop_check)
        if reason:
            raise voice_errors.VoiceAborted(reason)
        with self._lock:
            reason = winproc.stop_reason(stop_check)
            if reason:
                raise voice_errors.VoiceAborted(reason)
            if self._proc is None or self._proc.poll() is not None:
                self._stop_unlocked()
                self._start_unlocked()
            proc = self._proc
            lines = self._lines
            try:
                raw = (json.dumps(payload, ensure_ascii=True,
                                  separators=(",", ":")) + "\n").encode("ascii")
                proc.stdin.write(raw)
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                detail = self._diagnostics_unlocked()
                self._stop_unlocked()
                suffix = f" ({detail})" if detail else ""
                raise voice_errors.VoiceError(
                    f"Silero synthesis failed: helper write failed: {exc}{suffix}"
                ) from exc
            deadline = time.monotonic() + float(timeout)
            stop_reason: str | None = None
            stop_grace_deadline: float | None = None
            while True:
                reason = winproc.stop_reason(stop_check)
                if reason and stop_reason is None:
                    stop_reason = reason
                    stop_grace_deadline = (time.monotonic()
                                           + SYNTH_STOP_GRACE_SECONDS)
                if (stop_grace_deadline is not None
                        and time.monotonic() >= stop_grace_deadline):
                    self._stop_unlocked()
                    raise voice_errors.VoiceAborted(stop_reason or "stopped")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._stop_unlocked()
                    raise voice_errors.VoiceError(
                        f"Silero synthesis timed out after {timeout:g} s")
                wait_timeout = min(SYNTH_WORKER_POLL_SECONDS, remaining)
                if stop_grace_deadline is not None:
                    wait_timeout = min(
                        wait_timeout,
                        max(0.0, stop_grace_deadline - time.monotonic()))
                try:
                    line = lines.get(timeout=wait_timeout)
                except queue.Empty:
                    continue
                if line is None:
                    code = proc.poll()
                    detail = self._diagnostics_unlocked()
                    self._stop_unlocked()
                    if stop_reason is not None:
                        raise voice_errors.VoiceAborted(stop_reason)
                    message = (f"Silero synthesis failed: helper exited with "
                               f"code {code}")
                    if detail:
                        message += f": {detail}"
                    raise voice_errors.VoiceError(message)
                try:
                    response = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(response, dict):
                    continue
                if stop_reason is not None:
                    raise voice_errors.VoiceAborted(stop_reason)
                if response.get("ok"):
                    return response
                error = str(response.get("error") or "unknown error")[:500]
                raise voice_errors.VoiceError(
                    f"Silero synthesis failed: {error}")


_SILERO_WORKER = _SileroWorkerClient()


def silero_worker_available() -> bool:
    """Return whether the isolated Python runtime and persistent Silero helper exist."""
    return venv_python().is_file() and SYNTH_WORKER_SCRIPT.is_file()


def warmup_silero(voice: str, *, stop_check=None,
                  timeout: float = SYNTH_TIMEOUT_SECONDS) -> None:
    """Load and warm the Silero engine in the persistent helper for voice.

    Raises VoiceError when the voice is unavailable or the helper fails/times
    out, and VoiceAborted when stop_check reports pause, close or HUD loss.
    """
    if not voice_ready("silero", voice):
        raise voice_errors.VoiceError(
            f"Silero voice '{voice}' is not installed; run {SILERO_INSTALL_HINT}")
    if not silero_worker_available():
        raise voice_errors.VoiceError(
            "Silero persistent runtime is unavailable; reinstall with "
            "scripts/install_voice.py")
    _SILERO_WORKER.request({
        "cmd": "warmup",
        "backend": "silero",
        "models_dir": str(silero_model_dir().resolve()),
        "version": SILERO_MODEL_VERSION,
        "voice": voice,
    }, stop_check=stop_check, timeout=timeout)


def synthesize_silero_warm(text: str, voice: str, rate: int, out_wav: Path, *,
                           stop_check=None,
                           timeout: float = SYNTH_TIMEOUT_SECONDS) -> None:
    """Synthesize text to out_wav with the persistent Silero helper.

    Reuses the loaded/warmed engine across calls in this WinFrame process.
    Raises VoiceError when the voice/runtime is missing, synthesis fails or
    times out, and VoiceAborted when stop_check reports a reason.
    """
    if not voice_ready("silero", voice):
        raise voice_errors.VoiceError(
            f"Silero voice '{voice}' is not installed; run {SILERO_INSTALL_HINT}")
    if not silero_worker_available():
        raise voice_errors.VoiceError(
            "Silero synthesis failed: persistent runtime is unavailable; "
            "reinstall with scripts/install_voice.py")
    payload, ssml = _silero_input(text, rate)
    out_path = Path(out_wav).resolve()
    _SILERO_WORKER.request({
        "cmd": "synthesize",
        "backend": "silero",
        "models_dir": str(silero_model_dir().resolve()),
        "version": SILERO_MODEL_VERSION,
        "voice": voice,
        "text": payload,
        "ssml": ssml,
        "output": str(out_path),
    }, stop_check=stop_check, timeout=timeout)
    if not out_path.is_file() or out_path.stat().st_size <= 0:
        raise voice_errors.VoiceError(
            "Silero synthesis failed: output WAV was not created")


def shutdown_neural_worker() -> None:
    """Stop this process's persistent neural helper and release its memory."""
    _SILERO_WORKER.shutdown()


def play_wav(path: Path, stop_check=None,
             timeout_seconds: float | None = None) -> None:
    """Play a 16-bit mono/stereo PCM WAV synchronously on the default output.

    stop_check is polled during playback; a non-empty reason stops the stream
    and raises VoiceAborted. timeout_seconds bounds synthesis-independent
    playback and raises VoiceError when exceeded; None disables the timeout.
    """
    try:
        import numpy as np
        import sounddevice as sd
    except Exception as exc:
        raise voice_errors.VoiceError(
            "sounddevice and numpy are required to play neural TTS audio") from exc
    started = time.monotonic()
    deadline = (started + float(timeout_seconds)
                if timeout_seconds is not None else None)
    try:
        with wave.open(str(path), "rb") as wav:
            channels = wav.getnchannels()
            width = wav.getsampwidth()
            sample_rate = wav.getframerate()
            raw = wav.readframes(wav.getnframes())
        if width != 2:
            raise voice_errors.VoiceError(
                f"unsupported WAV sample width: {width * 8} bit")
        audio = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        if channels > 1:
            audio = audio.reshape(-1, channels).mean(axis=1)
        reason = winproc.stop_reason(stop_check)
        if reason:
            raise voice_errors.VoiceAborted(reason)
        sd.play(audio, sample_rate)
        try:
            stream = None
            try:
                stream = sd.get_stream()
            except Exception:
                stream = None
            while True:
                reason = winproc.stop_reason(stop_check)
                if reason:
                    raise voice_errors.VoiceAborted(reason)
                if deadline is not None and time.monotonic() >= deadline:
                    raise voice_errors.VoiceError(
                        f"audio playback timed out after {timeout_seconds:g} s")
                if stream is None or not getattr(stream, "active", False):
                    break
                time.sleep(0.05)
            sd.wait()
            reason = winproc.stop_reason(stop_check)
            if reason:
                raise voice_errors.VoiceAborted(reason)
        except Exception:
            try:
                sd.stop()
            except Exception:
                pass
            raise
    except voice_errors.VoiceError:
        raise
    except Exception as exc:
        raise voice_errors.VoiceError(
            f"audio playback failed: {type(exc).__name__}: {exc}") from exc


def synthesize_and_play_silero(text: str, voice: str, rate: int, *,
                               stop_check=None,
                               timeout: float | None = None) -> None:
    """Synthesize with the warm Silero helper and play synchronously.

    stop_check aborts either synthesis waiting or playback; timeout optionally
    bounds both phases together and raises VoiceError on expiry.
    """
    deadline = (time.monotonic() + float(timeout)
                if timeout is not None else None)
    try:
        paths.VOICE_TMP_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix="tts-", suffix=".wav", dir=str(paths.VOICE_TMP_DIR))
        os.close(fd)
        out_wav = Path(tmp_name)
    except OSError as exc:
        raise voice_errors.VoiceError(f"cannot create TTS temp file: {exc}") from exc
    try:
        synth_timeout = SYNTH_TIMEOUT_SECONDS
        if deadline is not None:
            synth_timeout = max(0.1, deadline - time.monotonic())
        synthesize_silero_warm(text, voice, rate, out_wav,
                               stop_check=stop_check, timeout=synth_timeout)
        play_timeout = None
        if deadline is not None:
            play_timeout = max(0.1, deadline - time.monotonic())
        play_wav(out_wav, stop_check=stop_check, timeout_seconds=play_timeout)
    finally:
        try:
            out_wav.unlink()
        except OSError:
            pass


def synthesize_and_play(backend: str, text: str, voice: str, rate: int) -> None:
    """Synthesize with a local neural backend and play the WAV synchronously."""
    try:
        paths.VOICE_TMP_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix="tts-", suffix=".wav", dir=str(paths.VOICE_TMP_DIR))
        os.close(fd)
        out_wav = Path(tmp_name)
    except OSError as exc:
        raise voice_errors.VoiceError(f"cannot create TTS temp file: {exc}") from exc
    try:
        if backend == "piper":
            synthesize_piper(text, voice, rate, out_wav)
        elif backend == "silero":
            synthesize_silero(text, voice, rate, out_wav)
        else:
            raise voice_errors.VoiceError(f"unsupported neural TTS backend: {backend}")
        play_wav(out_wav)
    finally:
        try:
            out_wav.unlink()
        except OSError:
            pass
