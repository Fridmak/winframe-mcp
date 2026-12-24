"""Persistent neural TTS helper process for the optional Silero backend.

Runs under the isolated TTS virtual environment and keeps the ONNX engine in
memory across JSON-line requests so later utterances skip model loading and
first-run graph warm-up. The WinFrame process owns the process lifetime and
terminates it on barge-in, abort or exit.
"""
from __future__ import annotations

import json
import sys


def _respond(payload: dict) -> bool:
    """Write one compact JSON response line and flush it; return False on a closed pipe."""
    try:
        line = json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n"
        sys.stdout.buffer.write(line.encode("ascii"))
        sys.stdout.buffer.flush()
        return True
    except (BrokenPipeError, OSError):
        return False


def _silero_engine(models_dir: str, version: str, engines: dict):
    """Return the cached Silero engine for a model directory/version pair."""
    key = ("silero", models_dir, version)
    engine = engines.get(key)
    if engine is None:
        from silero_onnx.engine import SileroTTS

        engine = SileroTTS(model_dir=models_dir, version=version)
        engines[key] = engine
    return engine


def _require_text(value) -> str:
    """Validate a non-empty request string or raise ValueError."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("text must be a non-empty string")
    return value


def _require_name(value, label: str) -> str:
    """Validate a non-empty identifier-like request string or raise ValueError."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def handle_request(request: dict, engines: dict) -> dict:
    """Execute one protocol request against the engine cache and return a response."""
    if not isinstance(request, dict):
        raise ValueError("request must be a JSON object")
    command = request.get("cmd")
    if command == "shutdown":
        return {"ok": True, "shutdown": True}
    backend = _require_name(request.get("backend"), "backend")
    if backend != "silero":
        raise ValueError(f"unsupported persistent TTS backend '{backend}'")
    models_dir = _require_name(request.get("models_dir"), "models_dir")
    version = _require_name(request.get("version"), "version")
    voice = _require_name(request.get("voice"), "voice")
    engine = _silero_engine(models_dir, version, engines)
    if command == "warmup":
        engine.synthesize("Да.", speaker=voice)
        return {"ok": True}
    if command != "synthesize":
        raise ValueError(f"unknown command '{command}'")
    text = _require_text(request.get("text"))
    output = _require_name(request.get("output"), "output")
    ssml = bool(request.get("ssml"))
    engine.synthesize_to_file(text, output, speaker=voice, ssml=ssml)
    return {"ok": True}


def _handle_line(raw: bytes, engines: dict) -> tuple[bool, bool]:
    """Process one request line; return (keep_running, response_written)."""
    try:
        request = json.loads(raw.decode("utf-8"))
        response = handle_request(request, engines)
    except Exception as exc:
        return True, _respond({
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        })
    keep_running = not bool(response.get("shutdown"))
    return keep_running, _respond(response)


def main() -> int:
    """Read JSON-line synthesis/warmup requests from stdin until EOF or shutdown."""
    engines: dict = {}
    for raw in sys.stdin.buffer:
        if not raw.strip():
            continue
        keep_running, written = _handle_line(raw, engines)
        if not written or not keep_running:
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
