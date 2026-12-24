"""Download/install optional WinFrame TTS voices and select the active one.

Usage (run with WinFrame's Python; requires uv):
  python scripts/install_voice.py --list
  python scripts/install_voice.py --voice sapi
  python scripts/install_voice.py --voice piper-dmitri
  python scripts/install_voice.py --voice silero-baya --accept-license

Optional runtimes and models are stored under %LOCALAPPDATA%\\winframe\\tts.
Silero v5_6_ru weights/runtime are CC BY-NC-SA 4.0 (non-commercial); passing
--accept-license confirms the user agrees to that license.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import control_state  # noqa: E402
import voice_backends  # noqa: E402

PIPER_WHEEL_URL = (
    "https://github.com/OHF-Voice/piper1-gpl/releases/download/v1.9.2/"
    "piper_tts-1.9.2-cp39-abi3-win_amd64.whl")
PIPER_WHEEL_NAME = "piper_tts-1.9.2-cp39-abi3-win_amd64.whl"
PIPER_VOICE_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main"
SILERO_SOURCE_URL = (
    "https://github.com/some1-in-here/silero-tts-onnx/archive/refs/heads/master.zip")
SILERO_MODEL_URL = (
    "https://github.com/some1-in-here/silero-tts-onnx/releases/download/v0.10.0/"
    "silero-v5_6_ru-onnx-48000.zip")


def find_uv() -> str:
    """Return the uv executable path or raise a clear error."""
    found = shutil.which("uv")
    if found:
        return found
    for candidate in (
        Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".local" / "bin" / "uv.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "uv" / "uv.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    raise SystemExit(
        "uv is required to install optional TTS runtimes; install uv from "
        "https://docs.astral.sh/uv/")


def parse_target(raw: str) -> tuple[str, str]:
    """Parse a target like sapi, piper-dmitri or silero-baya into (backend, voice)."""
    text = (raw or "").strip().lower()
    if text == "sapi":
        return "sapi", ""
    backend, sep, voice = text.partition("-")
    if not sep or backend not in ("piper", "silero") or not voice:
        raise SystemExit(
            "invalid voice target; use sapi, piper-<dmitri|denis|irina|natasha|ruslan> "
            "or silero-<baya|xenia|aidar|eugene|kseniya>")
    voices = voice_backends.PIPER_VOICES if backend == "piper" else voice_backends.SILERO_VOICES
    if voice not in voices:
        raise SystemExit(
            f"unknown {backend} voice '{voice}'; choose from: {', '.join(voices)}")
    return backend, voice


def download_file(url: str, dest: Path, label: str) -> None:
    """Download url to dest atomically, skipping an existing non-empty file."""
    if dest.exists() and dest.stat().st_size > 0:
        print(f"[skip] {label}: already downloaded ({dest.stat().st_size} bytes)")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    print(f"[get ] {label} ...")
    try:
        with urllib.request.urlopen(url, timeout=120) as response, open(tmp, "wb") as out:
            while True:
                chunk = response.read(1024 * 256)
                if not chunk:
                    break
                out.write(chunk)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    print(f"[ok  ] {label}: {dest.stat().st_size} bytes")


def run(cmd: list[str], label: str) -> None:
    """Run an installer subprocess and abort with its exit code on failure."""
    print(f"[run ] {label}")
    proc = subprocess.run(cmd)
    if proc.returncode != 0:
        raise SystemExit(f"{label} failed with exit code {proc.returncode}")


def ensure_runtime(uv: str) -> None:
    """Create the isolated TTS virtual environment if needed."""
    python = voice_backends.venv_python()
    if python.is_file():
        return
    voice_backends.venv_dir().parent.mkdir(parents=True, exist_ok=True)
    run([uv, "venv", "--python", "3.14", str(voice_backends.venv_dir())],
        "create TTS runtime venv")


def install_piper(uv: str, voice: str) -> None:
    """Install the Piper runtime and one Russian voice model."""
    ensure_runtime(uv)
    wheel = voice_backends.tts_root() / "cache" / PIPER_WHEEL_NAME
    download_file(PIPER_WHEEL_URL, wheel, "piper-tts wheel")
    run([uv, "pip", "install", "--python", str(voice_backends.venv_python()), str(wheel)],
        "install piper-tts")
    model = voice_backends.piper_model_path(voice)
    config = voice_backends.piper_config_path(voice)
    rel_dir = f"ru/ru_RU/{voice}/medium"
    filename = f"ru_RU-{voice}-medium.onnx"
    download_file(f"{PIPER_VOICE_BASE}/{rel_dir}/{filename}", model, f"Piper voice {voice}")
    download_file(f"{PIPER_VOICE_BASE}/{rel_dir}/{filename}.json", config,
                  f"Piper voice {voice} config")


def install_silero(uv: str, voice: str, accept_license: bool) -> None:
    """Install the silero-onnx runtime and the v5_6_ru model bundle."""
    if not accept_license:
        raise SystemExit(
            "Silero model and runtime are licensed CC BY-NC-SA 4.0 (non-commercial). "
            "Re-run with --accept-license only if you accept that license.")
    ensure_runtime(uv)
    cache = voice_backends.tts_root() / "cache"
    source_zip = cache / "silero-tts-onnx-master.zip"
    download_file(SILERO_SOURCE_URL, source_zip, "silero-tts-onnx source")
    extract_root = Path(tempfile.mkdtemp(prefix="silero-src-", dir=str(cache)))
    try:
        with zipfile.ZipFile(source_zip) as zf:
            zf.extractall(extract_root)
        projects = [p for p in extract_root.iterdir() if p.is_dir()]
        if not projects:
            raise SystemExit("silero-onnx source archive has no project directory")
        run([uv, "pip", "install", "--python", str(voice_backends.venv_python()),
             str(projects[0])], "install silero-onnx runtime")
    finally:
        shutil.rmtree(extract_root, ignore_errors=True)
    model_dir = voice_backends.silero_model_dir()
    if not voice_backends.silero_bundle_ready():
        model_zip = cache / "silero-v5_6_ru-onnx-48000.zip"
        download_file(SILERO_MODEL_URL, model_zip, "Silero v5_6_ru model bundle")
        extract_root = Path(tempfile.mkdtemp(prefix="silero-model-", dir=str(cache)))
        try:
            with zipfile.ZipFile(model_zip) as zf:
                zf.extractall(extract_root)
            bundle = next(extract_root.rglob("bundle-v5_6_ru.json"), None)
            if bundle is None:
                raise SystemExit("Silero model archive has no bundle-v5_6_ru.json")
            model_dir.parent.mkdir(parents=True, exist_ok=True)
            if model_dir.exists():
                shutil.rmtree(model_dir, ignore_errors=True)
            shutil.copytree(bundle.parent, model_dir)
        finally:
            shutil.rmtree(extract_root, ignore_errors=True)
    if not voice_backends.silero_bundle_ready():
        raise SystemExit("Silero model bundle is incomplete after extraction")


def show_status() -> None:
    """Print the active selection and installed voice models with sizes."""
    config = control_state.TTS_CONFIG_STATE.get()
    print(f"active config: backend={config['backend']} voice={config['voice'] or '(default)'}")
    for backend in ("sapi", "piper", "silero"):
        ready = voice_backends.backend_ready(backend)
        voices = voice_backends.installed_voices(backend)
        print(f"  {backend}: ready={ready} voices={', '.join(voices) if voices else '-'}")
    root = voice_backends.tts_root()
    if root.exists():
        total = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
        print(f"TTS directory: {root} ({total / 1024 / 1024:.1f} MB)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install a WinFrame TTS voice")
    parser.add_argument("--voice", help="sapi, piper-<voice> or silero-<voice>")
    parser.add_argument("--list", action="store_true", help="show installed voices and exit")
    parser.add_argument("--accept-license", action="store_true",
                        help="accept Silero CC BY-NC-SA 4.0 non-commercial license")
    parser.add_argument("--no-activate", action="store_true",
                        help="install only; do not make this backend/voice active")
    args = parser.parse_args(argv)
    if args.list or not args.voice:
        show_status()
        return 0 if args.list else 2
    backend, voice = parse_target(args.voice)
    uv = find_uv()
    if backend == "sapi":
        voice = ""
    elif backend == "piper":
        install_piper(uv, voice)
    else:
        install_silero(uv, voice, args.accept_license)
    if not args.no_activate:
        selection = control_state.TTS_CONFIG_STATE.set(backend, voice)
        print(f"[set ] active voice: backend={selection['backend']} voice={selection['voice'] or '(default)'}")
    shutil.rmtree(voice_backends.tts_root() / "cache", ignore_errors=True)
    print("[done]")
    show_status()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
