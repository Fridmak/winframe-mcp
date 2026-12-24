import json
import os
import sys
import threading
import time
import types
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
import pytest

import control_state
import paths
import voice_audio
import voice_backends
import voice_daemon
import voice_engine
import voice_speech
import voice_store
import voice_synth_worker
import voice_tts
import winproc
import overlay_render
import overlay
import voice
import voice_errors


@pytest.fixture
def voice_env(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "VOICE_STATE_PATH", tmp_path / "voice.json")
    monkeypatch.setattr(paths, "VOICE_LIVE_PATH", tmp_path / "voice-live.json")
    monkeypatch.setattr(paths, "VOICE_INBOX_PATH", tmp_path / "voice-inbox.json")
    monkeypatch.setattr(paths, "DAEMON_STATUS_PATH", tmp_path / "voice-daemon.json")
    monkeypatch.setattr(paths, "DAEMON_LOG_PATH", tmp_path / "voice-daemon.log")
    monkeypatch.setattr(paths, "VOICE_TMP_DIR", tmp_path / "voice-tmp")
    monkeypatch.setattr(voice_tts, "AUDIO_MUTEX_NAME",
                        f"Local\\WinFrameVoiceTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_store, "INBOX_MUTEX_NAME",
                        f"Local\\WinFrameInboxTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_daemon, "DAEMON_MUTEX_NAME",
                        f"Local\\WinFrameDaemonTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_daemon, "DAEMON_LAUNCH_MUTEX_NAME",
                        f"Local\\WinFrameDaemonLaunchTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_daemon, "ensure_daemon", lambda: True)
    monkeypatch.setattr(voice, "MUTED_FLUSH_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(voice_daemon, "TENTATIVE_CAPTURES", [])
    monkeypatch.setattr(paths, "SPEECH_INTERRUPT_PATH",
                        tmp_path / "voice-interrupt.json")
    monkeypatch.setattr(paths, "SPEECH_QUEUE_PATH",
                        tmp_path / "voice-speech-queue.json")
    monkeypatch.setattr(paths, "TTS_CONFIG_PATH", tmp_path / "voice-tts.json")
    monkeypatch.setattr(paths, "TTS_DIR", tmp_path / "tts")
    monkeypatch.setattr(control_state, "TTS_CONFIG_STATE",
                        control_state.TtsConfigState(tmp_path / "voice-tts.json"))
    monkeypatch.setattr(paths, "HUD_PATH", tmp_path / "hud.json")
    monkeypatch.setattr(paths, "ACTIVITY_PATH", tmp_path / "activity.json")
    monkeypatch.setattr(voice_speech, "SPEECH_QUEUE_MUTEX",
                        f"Local\\WinFrameSpeechQueueTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_speech, "SPEECH_WORKER_MUTEX",
                        f"Local\\WinFrameSpeechWorkerTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_speech, "SPEECH_WORKER_LAUNCH_MUTEX",
                        f"Local\\WinFrameSpeechWorkerLaunchTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_speech, "ensure_worker", lambda: True)
    monkeypatch.setattr(control_state, "STATE",
                        control_state.ControlState(tmp_path / "control-state.json"))
    monkeypatch.setattr(control_state, "MIC_STATE",
                        control_state.MicState(tmp_path / "voice-mute.json"))
    monkeypatch.setattr(control_state, "RATE_STATE",
                        control_state.RateState(tmp_path / "voice-rate.json"))
    return tmp_path


class FakeStream:
    def __init__(self, sd: "FakeSD", blocks):
        self.sd = sd
        self.blocks = blocks
        self.calls = 0
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False

    def read(self, frames):
        index = self.calls
        self.calls += 1
        self.sd.reads = self.calls
        block = self.blocks[index] if index < len(self.blocks) else self.sd.silence
        return block.reshape(-1, 1), False


class FakeSD:
    def __init__(self, blocks=None):
        self.blocks = blocks or []
        self.silence = np.zeros(voice_audio.BLOCK_FRAMES, dtype=np.float32)
        self.streams = []
        self.reads = 0

    def InputStream(self, **kwargs):
        stream = FakeStream(self, self.blocks)
        self.streams.append(stream)
        return stream

    def query_devices(self, kind=None):
        if kind == "input":
            return {"name": "Fake Mic", "max_input_channels": 2, "default_samplerate": 48000}
        return {"name": "Fake Speaker", "max_output_channels": 2, "default_samplerate": 48000}


def _install_fake_piper(voice="dmitri"):
    python = voice_backends.venv_python()
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"exe")
    model = voice_backends.piper_model_path(voice)
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_bytes(b"onnx")
    voice_backends.piper_config_path(voice).write_text("{}", encoding="utf-8")


def _install_fake_silero():
    exe = voice_backends.silero_executable()
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"exe")
    directory = voice_backends.silero_model_dir()
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("acoustic_v5_6_ru.onnx", "vocoder_v5_6_ru.onnx",
                 "dur_predictor_v5_6_ru.onnx", "pitch_predictor_v5_6_ru.onnx",
                 "ngram_core.onnx", "silero_stress.onnx"):
        (directory / name).write_bytes(b"onnx")


def _blocks(spec):
    out = []
    for rms, count in spec:
        out.extend([np.full(voice_audio.BLOCK_FRAMES, rms, dtype=np.float32)] * count)
    return out


# --------------------------------------------------------------- configuration
def test_resolve_model_language_precedence(tmp_path, monkeypatch):
    appdata = tmp_path / "appdata"
    (appdata / "hex").mkdir(parents=True)
    (appdata / "hex" / "settings.json").write_text(json.dumps({
        "transcription": {"model": "whisper_large_v3_turbo", "language": "en"}
    }), encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.delenv("WINFRAME_VOICE_MODEL", raising=False)
    monkeypatch.delenv("WINFRAME_VOICE_LANGUAGE", raising=False)
    assert voice_engine.resolve_model() == "whisper_large_v3_turbo"
    assert voice_engine.resolve_language() == "en"
    monkeypatch.setenv("WINFRAME_VOICE_MODEL", "gigaam_v3")
    monkeypatch.setenv("WINFRAME_VOICE_LANGUAGE", "ru")
    assert voice_engine.resolve_model() == "gigaam_v3"
    assert voice_engine.resolve_language() == "ru"
    assert voice_engine.resolve_model("parakeet_v3") == "parakeet_v3"
    assert voice_engine.resolve_language("ru-RU") == "ru-RU"


def test_resolve_config_falls_back_and_validates(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "missing"))
    monkeypatch.delenv("WINFRAME_VOICE_MODEL", raising=False)
    monkeypatch.delenv("WINFRAME_VOICE_LANGUAGE", raising=False)
    assert voice_engine.resolve_model() == "gigaam_v3"
    assert voice_engine.resolve_language() == "ru"
    for bad in ("--help", "-m", "bad model", "x" * 60, ""):
        with pytest.raises(voice_errors.VoiceError):
            voice_engine.resolve_model(bad) if bad else voice_engine._validate_model(bad)
    for bad in ("--language", "r u", "ru_RU", "r"):
        with pytest.raises(voice_errors.VoiceError):
            voice_engine.resolve_language(bad)


def test_speak_validation(voice_env):
    with pytest.raises(voice_errors.VoiceError):
        voice_tts.speak("")
    with pytest.raises(voice_errors.VoiceError):
        voice_tts.speak("x" * (voice_tts.MAX_SPEAK_CHARS + 1))
    with pytest.raises(voice_errors.VoiceError):
        voice_tts.speak("ok", rate=11)
    with pytest.raises(voice_errors.VoiceError):
        voice_tts.speak("ok", voice="bad\nname")


# -------------------------------------------------------------------- speaking
def test_speak_runs_worker_writes_state_and_clears_it(voice_env, monkeypatch):
    seen = {}

    def fake_run_tts(text, voice_name, rate, stop_check=None):
        state = json.loads(paths.VOICE_STATE_PATH.read_text(encoding="utf-8"))
        seen.update(text=text, voice=voice_name, rate=rate, state=state)

    monkeypatch.setattr(voice_tts, "_run_tts", fake_run_tts)
    voice_tts.speak("  Привет, мир  ", voice="Irina", rate=2)
    assert seen["text"] == "Привет, мир"
    assert seen["voice"] == "Irina" and seen["rate"] == 2
    assert seen["state"]["mode"] == "speaking"
    assert seen["state"]["text"] == "Привет, мир"
    assert not paths.VOICE_STATE_PATH.exists()


def test_speak_abort_clears_state(voice_env, monkeypatch):
    def fake_run_tts(*args, **kwargs):
        raise voice_errors.VoiceAborted("paused by user")

    monkeypatch.setattr(voice_tts, "_run_tts", fake_run_tts)
    with pytest.raises(voice_errors.VoiceAborted, match="paused by user"):
        voice_tts.speak("Привет")
    assert not paths.VOICE_STATE_PATH.exists()


def test_speak_stop_before_lock(voice_env, monkeypatch):
    called = []
    monkeypatch.setattr(voice_tts, "_run_tts", lambda *a, **k: called.append(1))
    with pytest.raises(voice_errors.VoiceAborted, match="access closed"):
        voice_tts.speak("Привет", stop_check=lambda: "access closed by the user")
    assert called == []
    assert not paths.VOICE_STATE_PATH.exists()


def test_audio_lock_is_exclusive_and_released(voice_env):
    with voice_tts.audio_lock():
        assert voice_tts.audio_lock_busy()
        with pytest.raises(voice_errors.VoiceError, match="already in use"):
            voice_tts.speak("Привет")
    assert not voice_tts.audio_lock_busy()
    with voice_tts.audio_lock():
        assert voice_tts.audio_lock_busy()


def test_speak_uses_persisted_rate_unless_explicit(voice_env, monkeypatch):
    seen = []

    def fake_run_tts(text, voice_name, rate, stop_check=None):
        seen.append(rate)

    monkeypatch.setattr(voice_tts, "_run_tts", fake_run_tts)
    control_state.RATE_STATE.set(3)
    voice_tts.speak("Привет")
    voice_tts.speak("Привет", rate=-4)
    assert seen == [3, -4]


def test_tts_config_state_persists_validates_and_falls_back(tmp_path):
    path = tmp_path / "voice-tts.json"
    state = control_state.TtsConfigState(path)
    assert state.get() == {"backend": "sapi", "voice": ""}
    state.set("silero", "  baya  ")
    assert control_state.TtsConfigState(path).get() == {
        "backend": "silero", "voice": "baya"}
    with pytest.raises(ValueError, match="unknown TTS backend"):
        state.set("unknown")
    with pytest.raises(ValueError, match="single-line"):
        state.set("piper", "bad\nname")
    path.write_text("{broken", encoding="utf-8")
    stamp = time.time() + 5
    os.utime(path, (stamp, stamp))
    assert state.get() == {"backend": "sapi", "voice": ""}


def test_voice_backends_detect_installed_models(voice_env):
    _install_fake_piper("dmitri")
    _install_fake_silero()
    assert voice_backends.installed_piper_voices() == ["dmitri"]
    assert voice_backends.backend_ready("piper") is True
    assert voice_backends.voice_ready("piper", "dmitri") is True
    assert voice_backends.match_voice("silero", "BAYA") == "baya"
    assert voice_backends.match_voice("silero", "xe") == "xenia"
    assert "baya" in voice_backends.installed_silero_voices()
    described = voice_backends.describe_backends(sapi_voices=["Irina"])
    assert described["sapi"]["available"] is True
    assert described["piper"]["voices"] == ["dmitri"]
    assert described["silero"]["available"] is True
    assert "BY-NC-SA" in described["silero"]["license"]


def test_voice_tts_selection_validates_and_falls_back(voice_env):
    assert voice_tts.resolve_selection() == ("sapi", "")
    with pytest.raises(voice_errors.VoiceError, match="not installed"):
        voice_tts.set_selection("silero", "baya")
    _install_fake_piper("dmitri")
    _install_fake_silero()
    selected = voice_tts.set_selection("piper")
    assert selected == {"backend": "piper", "voice": "dmitri",
                        "available_voices": ["dmitri"]}
    assert voice_tts.resolve_selection() == ("piper", "dmitri")
    with pytest.raises(voice_errors.VoiceError, match="not installed for piper"):
        voice_tts.resolve_selection("missing")
    voice_tts.set_selection("silero", "xenia")
    assert voice_tts.resolve_selection() == ("silero", "xenia")
    assert voice_tts.resolve_selection("baya") == ("silero", "baya")
    voice_backends.silero_model_dir().joinpath("vocoder_v5_6_ru.onnx").unlink()
    assert voice_tts.resolve_selection() == ("sapi", "")


def test_speak_dispatches_to_selected_neural_backend(voice_env, monkeypatch):
    _install_fake_silero()
    control_state.TTS_CONFIG_STATE.set("silero", "baya")
    control_state.RATE_STATE.set(4)
    calls = []

    def fake_run_tts(text, voice_name, rate, stop_check=None, **kwargs):
        calls.append((text, voice_name, rate, kwargs))

    monkeypatch.setattr(voice_tts, "_run_tts", fake_run_tts)
    voice_tts.speak("Привет")
    assert calls == [("Привет", "baya", 4, {"backend": "silero"})]
    voice_backends.silero_executable().unlink()
    calls.clear()
    voice_tts.speak("Привет")
    assert calls == [("Привет", "", 4, {})]


def test_tts_worker_dispatches_neural_backend(voice_env, monkeypatch):
    calls = []

    def fake_play(backend, text, voice, rate):
        calls.append((backend, text, voice, rate))

    monkeypatch.setattr(voice_backends, "synthesize_and_play", fake_play)
    assert voice_tts.tts_worker_say("Привет", "baya", 2, "silero") == 0
    assert calls == [("silero", "Привет", "baya", 2)]

    def broken(*args, **kwargs):
        raise voice_errors.VoiceError("missing model")

    monkeypatch.setattr(voice_backends, "synthesize_and_play", broken)
    assert voice_tts.tts_worker_say("Привет", "baya", 2, "silero") == 1


def test_voice_backends_build_synthesis_commands(voice_env, monkeypatch):
    _install_fake_piper("dmitri")
    _install_fake_silero()
    seen = []

    class FakeProc:
        returncode = 0
        stderr = b""

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        out_index = cmd.index("--output_file") + 1 if "--output_file" in cmd else cmd.index("-o") + 1
        out_path = Path(cmd[out_index])
        assert not out_path.exists() or out_path.stat().st_size == 0
        with wave.open(str(out_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            w.writeframes(b"\x00\x00" * 100)
        return FakeProc()

    monkeypatch.setattr(voice_backends.subprocess, "run", fake_run)
    piper_wav = voice_env / "piper.wav"
    voice_backends.synthesize_piper("Привет", "dmitri", 5, piper_wav)
    assert "-m" in seen[0] and "piper_tts" in seen[0]
    assert "--length_scale" in seen[0]
    assert seen[0][seen[0].index("--length_scale") + 1] == "0.800"
    assert not (voice_env / "piper.txt").exists()
    silero_wav = voice_env / "silero.wav"
    voice_backends.synthesize_silero("Привет <мир>", "baya", 8, silero_wav)
    assert "--ssml" in seen[1]
    ssml = seen[1][seen[1].index("--ssml") + 1]
    assert "prosody rate='x-fast'" in ssml and "&lt;мир&gt;" in ssml
    assert seen[1][seen[1].index("--speaker") + 1] == "baya"

    class FailingProc:
        returncode = 1
        stderr = b"boom"

    monkeypatch.setattr(voice_backends.subprocess, "run", lambda *a, **k: FailingProc())
    with pytest.raises(voice_errors.VoiceError, match="Piper synthesis failed: boom"):
        voice_backends.synthesize_piper("Привет", "dmitri", 0, voice_env / "bad.wav")


def test_synth_worker_protocol_reuses_cached_engine(voice_env, monkeypatch):
    created = []
    calls = []

    class FakeEngine:
        def synthesize(self, text, speaker):
            calls.append(("warm", text, speaker))

        def synthesize_to_file(self, text, output, speaker, ssml):
            calls.append(("file", text, speaker, ssml))
            Path(output).write_bytes(b"RIFF")

    def fake_engine(models_dir, version, engines):
        key = ("silero", models_dir, version)
        if key not in engines:
            engines[key] = FakeEngine()
            created.append(key)
        return engines[key]

    monkeypatch.setattr(voice_synth_worker, "_silero_engine", fake_engine)
    engines = {}
    base = {
        "backend": "silero",
        "models_dir": str(voice_env),
        "version": "v5_6_ru",
        "voice": "baya",
    }
    assert voice_synth_worker.handle_request(
        {**base, "cmd": "warmup"}, engines) == {"ok": True}
    output = voice_env / "worker.wav"
    assert voice_synth_worker.handle_request({
        **base, "cmd": "synthesize", "text": "Привет", "ssml": False,
        "output": str(output),
    }, engines) == {"ok": True}
    assert output.read_bytes() == b"RIFF"
    assert len(created) == 1
    assert calls == [("warm", "Да.", "baya"), ("file", "Привет", "baya", False)]
    assert voice_synth_worker.handle_request({"cmd": "shutdown"}, engines) == {
        "ok": True, "shutdown": True}
    with pytest.raises(ValueError, match="unsupported persistent TTS backend"):
        voice_synth_worker.handle_request({**base, "cmd": "warmup",
                                           "backend": "piper"}, engines)


def test_silero_worker_client_reuses_process_and_warms_engine(
        voice_env, monkeypatch):
    _install_fake_silero()
    log = voice_env / "worker-log.txt"
    script = voice_env / "fake_synth_worker.py"
    script.write_text(
        "import json, pathlib, sys\n"
        f"log = pathlib.Path({str(log)!r})\n"
        "with log.open('a', encoding='utf-8') as f:\n"
        "    f.write('start;')\n"
        "for raw in sys.stdin.buffer:\n"
        "    if not raw.strip():\n"
        "        continue\n"
        "    req = json.loads(raw.decode('utf-8'))\n"
        "    with log.open('a', encoding='utf-8') as f:\n"
        "        f.write(str(req.get('cmd')) + ';')\n"
        "    if req.get('cmd') == 'synthesize':\n"
        "        pathlib.Path(req['output']).write_bytes(b'RIFF-test')\n"
        "    sys.stdout.write(json.dumps({'ok': True}) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "    if req.get('cmd') == 'shutdown':\n"
        "        break\n",
        encoding="utf-8")
    monkeypatch.setattr(voice_backends, "venv_python", lambda: Path(sys.executable))
    monkeypatch.setattr(voice_backends, "SYNTH_WORKER_SCRIPT", script)
    client = voice_backends._SileroWorkerClient()
    monkeypatch.setattr(voice_backends, "_SILERO_WORKER", client)
    try:
        voice_backends.warmup_silero("baya")
        first = voice_env / "one.wav"
        second = voice_env / "two.wav"
        voice_backends.synthesize_silero_warm("Привет", "baya", 0, first)
        voice_backends.synthesize_silero_warm("Ещё", "baya", 4, second)
        assert first.read_bytes() == b"RIFF-test"
        assert second.read_bytes() == b"RIFF-test"
        events = log.read_text(encoding="utf-8")
        assert events == "start;warmup;synthesize;synthesize;"
        assert client._proc is not None and client._proc.poll() is None
    finally:
        client.shutdown()


def test_silero_worker_request_aborts_and_terminates_helper(
        voice_env, monkeypatch):
    _install_fake_silero()
    script = voice_env / "slow_synth_worker.py"
    script.write_text(
        "import sys, time\n"
        "for raw in sys.stdin.buffer:\n"
        "    time.sleep(10)\n",
        encoding="utf-8")
    monkeypatch.setattr(voice_backends, "venv_python", lambda: Path(sys.executable))
    monkeypatch.setattr(voice_backends, "SYNTH_WORKER_SCRIPT", script)
    monkeypatch.setattr(voice_backends, "SYNTH_STOP_GRACE_SECONDS", 0.05)
    client = voice_backends._SileroWorkerClient()
    calls = {"count": 0}

    def stop_check():
        calls["count"] += 1
        return "paused by the user" if calls["count"] >= 3 else None

    with pytest.raises(voice_errors.VoiceAborted, match="paused by the user"):
        client.request({"cmd": "warmup"}, stop_check=stop_check, timeout=5)
    assert client._proc is None


def test_silero_worker_request_stop_keeps_warm_helper_when_idle(
        voice_env, monkeypatch):
    _install_fake_silero()
    script = voice_env / "brief_synth_worker.py"
    script.write_text(
        "import json, sys, time\n"
        "for raw in sys.stdin.buffer:\n"
        "    if not raw.strip():\n"
        "        continue\n"
        "    time.sleep(0.12)\n"
        "    sys.stdout.write(json.dumps({'ok': True}) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8")
    monkeypatch.setattr(voice_backends, "venv_python", lambda: Path(sys.executable))
    monkeypatch.setattr(voice_backends, "SYNTH_WORKER_SCRIPT", script)
    client = voice_backends._SileroWorkerClient()
    calls = {"count": 0}

    def stop_check():
        calls["count"] += 1
        return "manual stop" if calls["count"] >= 3 else None

    try:
        with pytest.raises(voice_errors.VoiceAborted, match="manual stop"):
            client.request({"cmd": "warmup"}, stop_check=stop_check, timeout=2)
        proc = client._proc
        assert proc is not None and proc.poll() is None
        pid = proc.pid
        assert client.request({"cmd": "warmup"}, timeout=2) == {"ok": True}
        assert client._proc is not None and client._proc.pid == pid
    finally:
        client.shutdown()


def test_play_wav_stops_on_stop_check(voice_env, monkeypatch):
    path = voice_env / "tone.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(48000)
        wav.writeframes(b"\x00\x00" * 4800)
    stopped = []
    stream = types.SimpleNamespace(active=True)
    fake_sd = types.ModuleType("sounddevice")

    def fake_play(audio, sample_rate):
        assert len(audio) == 4800 and sample_rate == 48000

    def fake_stop():
        stopped.append(True)
        stream.active = False

    fake_sd.play = fake_play
    fake_sd.get_stream = lambda: stream
    fake_sd.stop = fake_stop
    fake_sd.wait = lambda: None
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)
    calls = {"count": 0}

    def stop_check():
        calls["count"] += 1
        return "barge_in" if calls["count"] >= 2 else None

    with pytest.raises(voice_errors.VoiceAborted, match="barge_in"):
        voice_backends.play_wav(path, stop_check=stop_check)
    assert stopped == [True]


def test_run_tts_routes_silero_to_warm_helper(voice_env, monkeypatch):
    calls = []
    monkeypatch.setattr(voice_backends, "silero_worker_available", lambda: True)
    monkeypatch.setattr(
        voice_backends, "synthesize_and_play_silero",
        lambda text, voice, rate, *, stop_check=None, timeout=None:
            calls.append((text, voice, rate, timeout)))
    voice_tts._run_tts("Привет", "baya", 2, backend="silero")
    assert calls and calls[0][:3] == ("Привет", "baya", 2)
    assert calls[0][3] >= 20.0


def test_prewarm_async_warms_configured_silero_once(voice_env, monkeypatch):
    done = threading.Event()
    calls = []
    monkeypatch.setattr(voice_tts, "_PREWARM_ACTIVE", set())
    monkeypatch.setattr(voice_tts, "_PREWARM_DONE", set())
    monkeypatch.setattr(voice_tts, "resolve_selection",
                        lambda voice_override=None: ("silero", "baya"))
    monkeypatch.setattr(voice_backends, "silero_worker_available", lambda: True)
    monkeypatch.setattr(voice_backends, "voice_ready",
                        lambda backend, voice: True)

    def fake_warmup(voice):
        calls.append(voice)
        done.set()

    monkeypatch.setattr(voice_backends, "warmup_silero", fake_warmup)
    voice_tts.prewarm_async()
    assert done.wait(timeout=2)
    deadline = time.monotonic() + 2
    while ("silero", "baya") not in voice_tts._PREWARM_DONE and time.monotonic() < deadline:
        time.sleep(0.01)
    voice_tts.prewarm_async()
    time.sleep(0.05)
    assert calls == ["baya"]


def test_install_voice_target_parsing():
    import importlib.util

    script = Path(__file__).resolve().parent.parent / "scripts" / "install_voice.py"
    spec = importlib.util.spec_from_file_location("install_voice_script", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.parse_target("sapi") == ("sapi", "")
    assert module.parse_target("piper-dmitri") == ("piper", "dmitri")
    assert module.parse_target("silero-baya") == ("silero", "baya")
    for bad in ("piper-nobody", "silero-custom", "unknown"):
        with pytest.raises(SystemExit):
            module.parse_target(bad)


def test_rate_state_persists_clamps_and_falls_back(tmp_path):
    path = tmp_path / "voice-rate.json"
    state = control_state.RateState(path)
    assert state.get() == 0
    assert state.adjust(1) == 1
    assert control_state.RateState(path).get() == 1
    assert state.set(99) == 10
    assert state.adjust(5) == 10
    assert state.set(-99) == -10
    assert state.get() == -10
    path.write_text("{broken", encoding="utf-8")
    stamp = time.time() + 5
    os.utime(path, (stamp, stamp))
    assert control_state.RateState(path).get() == 0


def test_speak_interrupted_by_user_clears_state(voice_env, monkeypatch):
    def fake_run_tts(text, voice_name, rate, stop_check=None):
        control_state.request_speech_interrupt("barge_in")
        reason = stop_check()
        assert reason == voice_tts._BARGE_IN_SENTINEL + ":barge_in"
        raise voice_errors.VoiceAborted(reason)

    monkeypatch.setattr(voice_tts, "_run_tts", fake_run_tts)
    with pytest.raises(voice_errors.VoiceInterrupted, match="started speaking") as exc:
        voice_tts.speak("Длинная фраза")
    assert exc.value.source == "barge_in"
    assert not paths.VOICE_STATE_PATH.exists()
    assert not paths.SPEECH_INTERRUPT_PATH.exists()


def test_manual_stop_interrupts_speech(voice_env, monkeypatch):
    def fake_run_tts(text, voice_name, rate, stop_check=None):
        control_state.request_speech_interrupt()
        reason = stop_check()
        assert reason == voice_tts._BARGE_IN_SENTINEL + ":manual"
        raise voice_errors.VoiceAborted(reason)

    monkeypatch.setattr(voice_tts, "_run_tts", fake_run_tts)
    with pytest.raises(voice_errors.VoiceInterrupted, match="stopped by the user") as exc:
        voice_tts.speak("Длинная фраза")
    assert exc.value.source == "manual"


def test_interrupt_request_must_be_fresh(voice_env):
    assert voice_tts._interrupt_requested(time.time()) is None
    control_state.request_speech_interrupt()
    assert voice_tts._interrupt_requested(time.time() - 1) == "manual"
    assert voice_tts._interrupt_requested(time.time() + 1) is None
    control_state.request_speech_interrupt("barge_in")
    assert voice_tts._interrupt_requested(time.time() - 1) == "barge_in"


# ------------------------------------------------------------------- listening
def test_endpoint_silence_seconds_env_and_default(monkeypatch):
    monkeypatch.delenv(voice_audio.SILENCE_ENV, raising=False)
    assert voice_audio.DEFAULT_SILENCE_SECONDS == 1.6
    assert voice_audio.endpoint_silence_seconds() == 1.6
    monkeypatch.setenv(voice_audio.SILENCE_ENV, "2.5")
    assert voice_audio.endpoint_silence_seconds() == 2.5
    monkeypatch.setenv(voice_audio.SILENCE_ENV, "0.05")
    assert voice_audio.endpoint_silence_seconds() == voice_audio.MIN_SILENCE_SECONDS
    monkeypatch.setenv(voice_audio.SILENCE_ENV, "bad")
    assert voice_audio.endpoint_silence_seconds() == 1.6


def test_record_wav_vad_writes_audio_and_releases_mic(voice_env, monkeypatch):
    fake = FakeSD(_blocks([(0.0, 3), (0.03, 6), (0.0, 20)]))
    monkeypatch.setattr(voice_audio, "open_sd", lambda: fake)
    path = voice_env / "clip.wav"
    voice_audio.record_wav(path, 3, 0.4)
    assert fake.streams[0].closed
    with wave.open(str(path), "rb") as wav:
        assert wav.getframerate() == voice_audio.SAMPLE_RATE
        assert 0.6 <= wav.getnframes() / wav.getframerate() < 2.0


def test_record_wav_emits_partials_during_speech(voice_env, monkeypatch):
    fake = FakeSD(_blocks([(0.0, 3), (0.03, 30), (0.0, 40)]))
    monkeypatch.setattr(voice_audio, "open_sd", lambda: fake)
    partials = []
    voice_audio.record_wav(voice_env / "clip.wav", 4, 0.4,
                           on_partial=lambda frames, started: partials.append(
                               (len(frames), started)))
    assert len(partials) >= 1
    block_seconds = voice_audio.BLOCK_FRAMES / voice_audio.SAMPLE_RATE
    interval_blocks = int(round(voice_audio.PARTIAL_INTERVAL_SECONDS / block_seconds))
    assert partials[0][0] >= interval_blocks
    assert partials[0][1] > 0
    assert fake.streams[0].closed


def test_trim_partial_frames_bounds_window():
    frames = list(range(1000))
    trimmed = voice_audio.trim_partial_frames(frames)
    block_seconds = voice_audio.BLOCK_FRAMES / voice_audio.SAMPLE_RATE
    assert len(trimmed) == int(round(voice_audio.PARTIAL_WINDOW_SECONDS / block_seconds))
    assert trimmed[-1] == frames[-1]
    short = frames[:10]
    assert voice_audio.trim_partial_frames(short) is short


def test_record_wav_partial_callback_error_is_ignored(voice_env, monkeypatch):
    fake = FakeSD(_blocks([(0.0, 3), (0.03, 25), (0.0, 20)]))
    monkeypatch.setattr(voice_audio, "open_sd", lambda: fake)

    def broken(frames, started):
        raise RuntimeError("partial failed")

    path = voice_env / "clip.wav"
    voice_audio.record_wav(path, 4, 0.4, on_partial=broken)
    assert path.exists()


def test_noise_reduction_attenuates_steady_background(voice_env):
    rng = np.random.default_rng(7)
    noise_frames = [rng.normal(0, 0.01, voice_audio.BLOCK_FRAMES).astype(np.float32)
                    for _ in range(8)]
    profile = voice_audio._noise_profile(noise_frames)
    assert profile is not None
    quiet = rng.normal(0, 0.01, voice_audio.BLOCK_FRAMES).astype(np.float32)
    cleaned = voice_audio._denoise_frame(quiet, profile)
    rms_before = float(np.sqrt(np.mean(quiet * quiet)))
    rms_after = float(np.sqrt(np.mean(cleaned * cleaned)))
    assert rms_after < rms_before * 0.6
    untouched = voice_audio._denoise_frame(quiet, None)
    assert untouched is quiet


def test_record_wav_rejects_steady_background_noise(voice_env, monkeypatch):
    fake = FakeSD(_blocks([(0.01, 25)]))
    monkeypatch.setattr(voice_audio, "open_sd", lambda: fake)
    with pytest.raises(voice_errors.NoSpeech):
        voice_audio.record_wav(voice_env / "noise.wav", 1.0, 0.4)
    assert fake.streams[0].closed


def test_record_wav_no_speech_raises_and_releases_mic(voice_env, monkeypatch):
    fake = FakeSD([])
    monkeypatch.setattr(voice_audio, "open_sd", lambda: fake)
    path = voice_env / "clip.wav"
    with pytest.raises(voice_errors.NoSpeech):
        voice_audio.record_wav(path, 3, 0.4)
    assert fake.reads == int(3 / (voice_audio.BLOCK_FRAMES / voice_audio.SAMPLE_RATE))
    assert fake.streams[0].closed
    assert not path.exists()


def test_record_wav_abort_closes_stream(voice_env, monkeypatch):
    fake = FakeSD([])
    monkeypatch.setattr(voice_audio, "open_sd", lambda: fake)

    def stop():
        return "paused by user" if fake.reads >= 3 else None

    with pytest.raises(voice_errors.VoiceAborted, match="paused by user"):
        voice_audio.record_wav(voice_env / "clip.wav", 3, 0.4, stop_check=stop)
    assert fake.streams[0].closed


def test_muting_mid_recording_aborts_and_releases_mic(voice_env, monkeypatch):
    fake = FakeSD([])
    monkeypatch.setattr(voice_audio, "open_sd", lambda: fake)

    def stop():
        if fake.reads >= 3:
            control_state.MIC_STATE.set_muted(True)
        return None

    with pytest.raises(voice_errors.MicMuted):
        voice_audio.record_wav(voice_env / "clip.wav", 3, 0.4, stop_check=stop)
    assert fake.streams[0].closed


def test_listen_returns_queued_message_without_opening_mic(voice_env, monkeypatch):
    monkeypatch.setattr(voice_audio, "open_sd", lambda: pytest.fail("must not open audio"))
    voice_store.inbox_add("привет", 1.0)
    assert voice.listen(timeout_seconds=3) == "привет"
    assert voice.inbox() == []


def test_listen_validation(voice_env, monkeypatch):
    monkeypatch.setattr(voice_audio, "open_sd", lambda: pytest.fail("must not open audio"))
    for kwargs in ({"timeout_seconds": 2}, {"timeout_seconds": 121},
                   {"timeout_seconds": float("nan")}):
        with pytest.raises(voice_errors.VoiceError):
            voice.listen(**kwargs)
    for bad in (-1, 121, float("nan")):
        with pytest.raises(voice_errors.VoiceError):
            voice.inbox(timeout_seconds=bad)


def test_listen_refuses_when_microphone_muted_without_queue(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "MUTED_FLUSH_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(voice_audio, "open_sd", lambda: pytest.fail("must not open audio"))
    control_state.MIC_STATE.set_muted(True)
    with pytest.raises(voice_errors.MicMuted):
        voice.listen(timeout_seconds=3)


def test_listen_returns_pre_mute_queue_even_while_muted(voice_env, monkeypatch):
    monkeypatch.setattr(voice_audio, "open_sd", lambda: pytest.fail("must not open audio"))
    voice_store.inbox_add("сказано до выключения", 0.5)
    control_state.MIC_STATE.set_muted(True)
    assert voice.listen(timeout_seconds=3) == "сказано до выключения"
    # queued messages remain readable through voice_inbox while muted
    voice_store.inbox_add("ещё одно", 0.5)
    assert [m["text"] for m in voice.inbox()] == ["ещё одно"]


def test_record_wav_flushes_captured_speech_when_muted(voice_env, monkeypatch):
    fake = FakeSD(_blocks([(0.0, 3), (0.03, 8)]))
    monkeypatch.setattr(voice_audio, "open_sd", lambda: fake)

    def stop():
        if fake.reads >= 6:
            control_state.MIC_STATE.set_muted(True)
        return None

    path = voice_env / "before-mute.wav"
    voice_audio.record_wav(path, 3, 0.4, stop_check=stop, flush_on_mute=True)
    assert fake.streams[0].closed
    with wave.open(str(path), "rb") as wav:
        assert wav.getnframes() / wav.getframerate() > 0.3


def test_inbox_waits_briefly_for_pre_mute_capture(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "MUTED_FLUSH_GRACE_SECONDS", 0.05)
    control_state.MIC_STATE.set_muted(True)
    started = time.monotonic()
    assert voice.inbox(timeout_seconds=0) == []
    assert time.monotonic() - started >= 0.04


def test_listen_aborts_on_stop_before_queue(voice_env, monkeypatch):
    monkeypatch.setattr(voice_audio, "open_sd", lambda: pytest.fail("must not open audio"))
    voice_store.inbox_add("late", 0.1)
    with pytest.raises(voice_errors.VoiceAborted, match="paused by user"):
        voice.listen(timeout_seconds=3, stop_check=lambda: "paused by user")
    assert len(voice.inbox()) == 1


def test_wait_for_message_filters_old_and_times_out(voice_env):
    voice_store.inbox_add("old", 0.1)
    with voice_store.inbox_lock():
        messages = voice_store.inbox_read_unlocked()
        messages[0]["created_at"] = time.time() - 100
        voice_store.inbox_write_unlocked(messages)
    assert voice._wait_for_message(0.05, min_created_at=time.time() - 10) is None
    found = voice._wait_for_message(0.05, min_created_at=time.time() - 200)
    assert found["text"] == "old" and found["created_at"] > 0
    assert voice.inbox() == []


def test_wait_for_message_extends_timeout_while_speech_active(voice_env):
    voice_store.write_live("ещё говорю")

    def finish_speech():
        time.sleep(0.10)
        voice_store.clear_live()
        time.sleep(0.25)
        voice_store.inbox_add("длинная фраза", 10.0)

    worker = threading.Thread(target=finish_speech, daemon=True)
    started = time.monotonic()
    worker.start()
    try:
        found = voice._wait_for_message(0.15, min_created_at=time.time() - 1)
    finally:
        worker.join(timeout=2)
        voice_store.clear_live()
    assert found is not None and found["text"] == "длинная фраза"
    assert time.monotonic() - started >= 0.3


def test_inbox_collects_trims_consumes_and_peeks(voice_env):
    for index in range(25):
        voice_store.inbox_add(f"m{index}", 0.1)
    peeked = voice.inbox(consume=False)
    assert len(peeked) == voice_store.MAX_INBOX_MESSAGES
    assert peeked[0]["text"] == "m5" and peeked[-1]["text"] == "m24"
    consumed = voice.inbox(consume=True)
    assert [m["text"] for m in consumed] == [m["text"] for m in peeked]
    assert voice.inbox() == []
    assert voice_store.inbox_count() == 0


def test_daemon_partial_snapshot_truncates_long_speech(voice_env, monkeypatch):
    class InlineThread:
        def __init__(self, target, args=(), kwargs=None, **kwargs_extra):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(voice_daemon.threading, "Thread", InlineThread)
    monkeypatch.setattr(voice_daemon, "gate_reason", lambda: None)
    monkeypatch.setattr(voice_engine, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice_engine, "resolve_language", lambda: "ru")
    monkeypatch.setattr(voice_engine, "transcribe_partial", lambda *a, **k: "хвост")
    seen = {}
    original_write = voice_audio.write_wav

    def tracking_write(path, frames, sr=voice_audio.SAMPLE_RATE):
        seen["frames"] = len(frames)
        original_write(path, frames, sr)

    monkeypatch.setattr(voice_audio, "write_wav", tracking_write)
    frames = [np.zeros(voice_audio.BLOCK_FRAMES, dtype=np.float32)] * 400
    generation = voice_daemon.next_live_generation()
    try:
        voice_daemon.queue_partial_snapshot(frames, time.time(), generation)
        block_seconds = voice_audio.BLOCK_FRAMES / voice_audio.SAMPLE_RATE
        assert seen["frames"] == int(round(voice_audio.PARTIAL_WINDOW_SECONDS / block_seconds))
        assert voice_store.read_live()["text"] == "… хвост"
    finally:
        voice_daemon.invalidate_live()


def test_speech_queue_validates_and_keeps_order(voice_env):
    voice_speech.clear_queue()
    first = voice_speech.enqueue("  Первая  ", voice="Irina", rate=2)
    second = voice_speech.enqueue("Вторая")
    assert first["text"] == "Первая" and first["voice"] == "Irina"
    assert first["rate"] == 2 and second["rate"] is None
    assert voice_speech.queue_count() == 2
    assert voice_speech.pop_next()["text"] == "Первая"
    assert voice_speech.pop_next()["text"] == "Вторая"
    assert voice_speech.pop_next() is None
    for bad_kwargs in ({"text": ""}, {"text": "ок", "rate": 11},
                       {"text": "ок", "voice": "bad\nname"}):
        with pytest.raises(voice_errors.VoiceError):
            voice_speech.enqueue(**bad_kwargs)
    for index in range(voice_speech.MAX_SPEECH_QUEUE_ITEMS):
        voice_speech.enqueue(f"m{index}")
    with pytest.raises(voice_errors.VoiceError, match="speech queue is full"):
        voice_speech.enqueue("лишняя")
    voice_speech.clear_queue()
    assert voice_speech.queue_count() == 0


def test_speech_worker_speaks_in_order_and_clears_on_interrupt(voice_env, monkeypatch):
    spoken = []
    second_spoken = threading.Event()
    stop_flag = threading.Event()

    def fake_speak(text, voice=None, rate=None, stop_check=None):
        spoken.append(text)
        assert stop_check() is None
        if text == "вторая":
            second_spoken.set()
            raise voice_errors.VoiceInterrupted()

    def fake_gate():
        return "paused by the user" if stop_flag.is_set() else None

    monkeypatch.setattr(voice_tts, "speak", fake_speak)
    monkeypatch.setattr(voice_speech, "gate_reason", fake_gate)
    monkeypatch.setattr(voice_speech, "WORKER_POLL_SECONDS", 0.01)
    voice_speech.enqueue("первая", rate=1)
    voice_speech.enqueue("вторая")
    voice_speech.enqueue("третья")
    worker = threading.Thread(target=voice_speech.speech_worker_loop, daemon=True)
    worker.start()
    try:
        assert second_spoken.wait(timeout=2)
        deadline = time.monotonic() + 2.0
        while voice_speech.queue_count() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert voice_speech.queue_count() == 0
    finally:
        stop_flag.set()
        worker.join(timeout=2)
    assert spoken == ["первая", "вторая"]


def test_speech_worker_requeues_when_audio_lock_busy(voice_env, monkeypatch):
    calls = []
    retried = threading.Event()
    stop_flag = threading.Event()

    def fake_speak(text, voice=None, rate=None, stop_check=None):
        calls.append(text)
        if len(calls) == 1:
            raise voice_errors.VoiceError(
                "voice audio is already in use by another WinFrame session; try again")
        retried.set()

    def fake_gate():
        return "paused by the user" if stop_flag.is_set() else None

    monkeypatch.setattr(voice_tts, "speak", fake_speak)
    monkeypatch.setattr(voice_speech, "gate_reason", fake_gate)
    monkeypatch.setattr(voice_speech, "WORKER_POLL_SECONDS", 0.01)
    monkeypatch.setattr(voice_speech, "AUDIO_BUSY_RETRY_SECONDS", 0.01)
    voice_speech.enqueue("один")
    worker = threading.Thread(target=voice_speech.speech_worker_loop, daemon=True)
    worker.start()
    try:
        assert retried.wait(timeout=2)
    finally:
        stop_flag.set()
        worker.join(timeout=2)
    assert calls == ["один", "один"]
    assert voice_speech.queue_count() == 0


def test_daemon_status_roundtrip(voice_env):
    voice_daemon.write_daemon_status()
    status = voice_store.read_daemon_status()
    assert status["pid"] == os.getpid()
    assert status["code_mtime"] == voice_daemon.code_mtime()
    voice_daemon.clear_daemon_status()
    assert voice_store.read_daemon_status() is None


def test_daemon_control_and_capture_reasons(voice_env, monkeypatch):
    monkeypatch.setattr(voice_daemon, "hud_visible", lambda: True)
    assert voice_daemon.control_reason() is None
    control_state.STATE.set_paused(True)
    assert voice_daemon.control_reason() == "paused by the user"
    control_state.STATE.close_access()
    assert voice_daemon.control_reason() == "access closed by the user"
    control_state.STATE.reopen()
    control_state.MIC_STATE.set_muted(True)
    assert voice_daemon.control_reason() == "microphone muted by the user"
    control_state.MIC_STATE.set_muted(False)
    monkeypatch.setattr(voice_daemon, "hud_visible", lambda: False)
    assert voice_daemon.control_reason() == "the HUD is not visible"
    monkeypatch.setattr(voice_daemon, "hud_visible", lambda: True)
    with voice_tts.audio_lock():
        assert voice_daemon.capture_stop_reason() == "assistant is speaking"


def test_daemon_transcribe_job_queues_and_deletes_wav(voice_env, monkeypatch):
    monkeypatch.setattr(voice_daemon, "gate_reason", lambda: None)
    monkeypatch.setattr(voice_engine, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice_engine, "resolve_language", lambda: "ru")
    seen = {}

    def fake_transcribe(path, model, language, stop_check=None):
        seen.update(path=path, model=model, language=language)
        return "нарисуй цветок"

    monkeypatch.setattr(voice_engine, "transcribe_fast", fake_transcribe)
    path = voice_env / "utterance.wav"
    path.write_bytes(b"RIFF")
    assert voice_daemon._TRANSCRIBE_SLOTS.acquire(blocking=False)
    voice_daemon.transcribe_job(path, time.time() - 1.0)
    messages = voice.inbox()
    assert [m["text"] for m in messages] == ["нарисуй цветок"]
    assert seen["model"] == "gigaam_v3" and seen["language"] == "ru"
    assert not path.exists()


def test_daemon_transcribe_job_queues_capture_muted_after_speech(voice_env, monkeypatch):
    monkeypatch.setattr(voice_daemon, "gate_reason", lambda: None)
    monkeypatch.setattr(voice_engine, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice_engine, "resolve_language", lambda: "ru")
    monkeypatch.setattr(voice_engine, "transcribe_fast", lambda *a, **k: "сказал до выключения")
    control_state.MIC_STATE.set_muted(True)
    path = voice_env / "utterance.wav"
    path.write_bytes(b"RIFF")
    assert voice_daemon._TRANSCRIBE_SLOTS.acquire(blocking=False)
    voice_daemon.transcribe_job(path, time.time())
    assert [m["text"] for m in voice.inbox()] == ["сказал до выключения"]
    assert not path.exists()


def test_daemon_transcribe_job_discards_on_pause(voice_env, monkeypatch):
    monkeypatch.setattr(voice_daemon, "gate_reason", lambda: "paused by the user")
    monkeypatch.setattr(voice_engine, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice_engine, "resolve_language", lambda: "ru")
    monkeypatch.setattr(voice_engine, "transcribe_fast", lambda *a, **k: pytest.fail("must not transcribe"))
    path = voice_env / "utterance.wav"
    path.write_bytes(b"RIFF")
    assert voice_daemon._TRANSCRIBE_SLOTS.acquire(blocking=False)
    voice_daemon.transcribe_job(path, time.time())
    assert voice.inbox() == []
    assert not path.exists()


def test_daemon_transcribe_job_waits_for_partial_lock(voice_env, monkeypatch):
    monkeypatch.setattr(voice_daemon, "gate_reason", lambda: None)
    monkeypatch.setattr(voice_engine, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice_engine, "resolve_language", lambda: "ru")
    called = threading.Event()

    def fake_fast(*args, **kwargs):
        called.set()
        return "после partial"

    monkeypatch.setattr(voice_engine, "transcribe_fast", fake_fast)
    path = voice_env / "lock.wav"
    path.write_bytes(b"RIFF")
    assert voice_daemon._TRANSCRIBE_SLOTS.acquire(blocking=False)
    assert voice_daemon._PARTIAL_LOCK.acquire(blocking=False)
    worker = threading.Thread(
        target=voice_daemon.transcribe_job, args=(path, time.time()), daemon=True)
    try:
        worker.start()
        time.sleep(0.05)
        assert not called.is_set()
    finally:
        voice_daemon._PARTIAL_LOCK.release()
    worker.join(timeout=2)
    assert called.is_set()
    assert [m["text"] for m in voice.inbox()] == ["после partial"]


def test_daemon_barge_in_interrupts_after_two_seconds_and_queues(voice_env, monkeypatch):
    class InlineThread:
        def __init__(self, target, args=(), kwargs=None, **kwargs_extra):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    fake = FakeSD(_blocks([(0.0, 3), (0.03, 50), (0.0, 30)]))
    monkeypatch.setattr(voice_audio, "open_sd", lambda: fake)
    monkeypatch.setattr(voice_daemon, "control_reason", lambda: None)
    monkeypatch.setattr(voice_daemon, "gate_reason", lambda: None)
    monkeypatch.setattr(voice_engine, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice_engine, "resolve_language", lambda: "ru")
    monkeypatch.setattr(voice_engine, "transcribe_partial",
                        lambda *a, **k: "я перебиваю")
    monkeypatch.setattr(voice_engine, "transcribe_fast",
                        lambda *a, **k: "подожди, я не договорил")
    live_seen = []
    original_write_live = voice_store.write_live

    def tracking_write_live(text, started_at=None):
        live_seen.append(text)
        original_write_live(text, started_at)

    monkeypatch.setattr(voice_store, "write_live", tracking_write_live)
    monkeypatch.setattr(voice_tts, "audio_lock_busy", lambda: True)
    monkeypatch.setattr(voice_daemon.threading, "Thread", InlineThread)
    voice_daemon.barge_in_monitor()
    assert paths.SPEECH_INTERRUPT_PATH.exists()
    assert [m["text"] for m in voice.inbox()] == ["подожди, я не договорил"]
    assert live_seen and all(text == "я перебиваю" for text in live_seen)
    assert not paths.VOICE_LIVE_PATH.exists()
    assert fake.streams[0].closed


def test_daemon_barge_in_short_speech_flushed_on_mute(voice_env, monkeypatch):
    class InlineThread:
        def __init__(self, target, args=(), kwargs=None, **kwargs_extra):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    class MuteAtSD(FakeSD):
        def InputStream(self, **kwargs):
            stream = super().InputStream(**kwargs)
            original_read = stream.read

            def read(frames):
                result = original_read(frames)
                if self.reads >= 75:
                    control_state.MIC_STATE.set_muted(True)
                return result

            stream.read = read
            return stream

    fake = MuteAtSD(_blocks([(0.0, 3), (0.03, 12), (0.0, 30),
                             (0.03, 12), (0.0, 40)]))
    monkeypatch.setattr(voice_audio, "DEFAULT_SILENCE_SECONDS", 0.8)
    monkeypatch.setattr(voice_audio, "open_sd", lambda: fake)
    monkeypatch.setattr(voice_daemon, "control_reason",
                        lambda: "microphone muted by the user"
                        if control_state.MIC_STATE.is_muted() else None)
    monkeypatch.setattr(voice_daemon, "gate_reason", lambda: None)
    monkeypatch.setattr(voice_engine, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice_engine, "resolve_language", lambda: "ru")
    monkeypatch.setattr(voice_engine, "transcribe_fast", lambda *a, **k: "короткая фраза")
    monkeypatch.setattr(voice_engine, "transcribe_partial", lambda *a, **k: "")
    monkeypatch.setattr(voice_tts, "audio_lock_busy", lambda: True)
    monkeypatch.setattr(voice_daemon.threading, "Thread", InlineThread)
    voice_daemon.barge_in_monitor()
    assert fake.streams[0].closed
    assert not paths.SPEECH_INTERRUPT_PATH.exists()
    messages = voice.inbox(timeout_seconds=0)
    assert [m["text"] for m in messages] == ["короткая фраза", "короткая фраза"]


def test_daemon_barge_in_ignores_short_sounds(voice_env, monkeypatch):
    fake = FakeSD(_blocks([(0.0, 3), (0.03, 20), (0.0, 40)]))
    monkeypatch.setattr(voice_audio, "open_sd", lambda: fake)
    monkeypatch.setattr(voice_daemon, "control_reason", lambda: None)
    monkeypatch.setattr(voice_tts, "audio_lock_busy", lambda: fake.reads < 25)
    monkeypatch.setattr(voice_engine, "transcribe_fast", lambda *a, **k: pytest.fail("must not transcribe"))
    monkeypatch.setattr(voice_engine, "transcribe_partial", lambda *a, **k: "")
    voice_daemon.barge_in_monitor()
    assert not paths.SPEECH_INTERRUPT_PATH.exists()
    assert voice.inbox() == []
    assert fake.streams[0].closed


def test_transcribe_builds_hex_command(monkeypatch):
    monkeypatch.setattr(voice_engine, "find_hex", lambda: r"C:\hex\hex.com")
    captured = {}

    def fake_run(cmd, *, timeout, stop_check=None, input_bytes=None):
        captured.update(cmd=cmd, timeout=timeout)
        return 0, "  Привет, мир.\n", ""

    monkeypatch.setattr(winproc, "run_monitored", fake_run)
    assert voice_engine.transcribe("clip.wav", "gigaam_v3", "ru") == "Привет, мир."
    assert captured["cmd"] == [
        r"C:\hex\hex.com", "transcribe", "clip.wav", "--model", "gigaam_v3",
        "--language", "ru"]
    assert captured["timeout"] == voice_engine.TRANSCRIBE_TIMEOUT_SECONDS


def test_transcribe_local_api_posts_wav_with_bearer(monkeypatch):
    monkeypatch.setattr(voice_engine, "local_api_info",
                        lambda: {"port": 61996, "token": "secret-token"})
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"transcript": "  Привет  "}).encode("utf-8")

    def fake_urlopen(request, timeout):
        captured.update(url=request.full_url, data=request.data, timeout=timeout,
                        headers=dict(request.header_items()), method=request.method)
        return FakeResponse()

    monkeypatch.setattr(voice_engine.urllib.request, "urlopen", fake_urlopen)
    out = voice_engine.transcribe_local_api(b"RIFF", "gigaam_v3", "ru")
    assert out == "Привет"
    assert captured["url"].endswith("/transcriptions?model=gigaam_v3&language=ru")
    assert captured["headers"]["Authorization"] == "Bearer secret-token"
    assert captured["headers"]["Content-type"] == "audio/wav"
    assert captured["data"] == b"RIFF" and captured["method"] == "POST"


def test_transcribe_local_api_errors(monkeypatch):
    monkeypatch.setattr(voice_engine, "local_api_info", lambda: None)
    with pytest.raises(voice_errors.VoiceError, match="local API is not available"):
        voice_engine.transcribe_local_api(b"RIFF", "gigaam_v3", "ru")
    monkeypatch.setattr(voice_engine, "local_api_info",
                        lambda: {"port": 1, "token": "t"})

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return self.payload

    monkeypatch.setattr(voice_engine.urllib.request, "urlopen",
                        lambda *a, **k: FakeResponse(b'{"transcript": ""}'))
    with pytest.raises(voice_errors.NoSpeech):
        voice_engine.transcribe_local_api(b"RIFF", "gigaam_v3", "ru")
    monkeypatch.setattr(voice_engine.urllib.request, "urlopen",
                        lambda *a, **k: FakeResponse(b"not json"))
    with pytest.raises(voice_errors.VoiceError, match="invalid JSON"):
        voice_engine.transcribe_local_api(b"RIFF", "gigaam_v3", "ru")


def test_transcribe_fast_falls_back_to_cli(voice_env, monkeypatch):
    path = voice_env / "clip.wav"
    path.write_bytes(b"RIFF")
    monkeypatch.setattr(voice_engine, "transcribe_local_api",
                        lambda *a, **k: (_ for _ in ()).throw(
                            voice_errors.VoiceError("api down")))
    monkeypatch.setattr(voice_engine, "transcribe",
                        lambda wav, model, language, stop_check=None: "из CLI")
    assert voice_engine.transcribe_fast(str(path), "gigaam_v3", "ru") == "из CLI"
    monkeypatch.setattr(voice_engine, "transcribe_local_api",
                        lambda *a, **k: (_ for _ in ()).throw(voice_errors.NoSpeech()))
    with pytest.raises(voice_errors.NoSpeech):
        voice_engine.transcribe_fast(str(path), "gigaam_v3", "ru")


def test_transcribe_fast_retries_local_api_when_hex_busy(voice_env, monkeypatch):
    path = voice_env / "clip.wav"
    path.write_bytes(b"RIFF")
    calls = []

    def flaky_api(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise voice_errors.VoiceError(
                "Hex local API transcription failed (HTTP 429): queue-full")
        return "готово"

    monkeypatch.setattr(voice_engine, "transcribe_local_api", flaky_api)
    monkeypatch.setattr(voice_engine.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(voice_engine, "transcribe",
                        lambda *a, **k: pytest.fail("must not fall back to CLI"))
    assert voice_engine.transcribe_fast(str(path), "gigaam_v3", "ru") == "готово"
    assert len(calls) == 2


def test_transcribe_fast_retries_cli_when_hex_busy(voice_env, monkeypatch):
    path = voice_env / "clip.wav"
    path.write_bytes(b"RIFF")
    monkeypatch.setattr(
        voice_engine, "transcribe_local_api",
        lambda *a, **k: (_ for _ in ()).throw(
            voice_errors.VoiceError("Hex local API is not available")))
    calls = []

    def flaky_cli(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise voice_errors.VoiceError(
                "Hex transcription failed (exit 1): hex: Hex is busy with "
                "another transcription; try again.")
        return "из CLI"

    monkeypatch.setattr(voice_engine, "transcribe", flaky_cli)
    monkeypatch.setattr(voice_engine.time, "sleep", lambda seconds: None)
    assert voice_engine.transcribe_fast(str(path), "gigaam_v3", "ru") == "из CLI"
    assert len(calls) == 2


def test_transcribe_partial_is_best_effort(voice_env, monkeypatch):
    path = voice_env / "clip.wav"
    path.write_bytes(b"RIFF")
    monkeypatch.setattr(voice_engine, "transcribe_local_api", lambda *a, **k: "поток")
    assert voice_engine.transcribe_partial(str(path), "gigaam_v3", "ru") == "поток"
    monkeypatch.setattr(voice_engine, "transcribe_local_api",
                        lambda *a, **k: (_ for _ in ()).throw(voice_errors.NoSpeech()))
    assert voice_engine.transcribe_partial(str(path), "gigaam_v3", "ru") == ""
    monkeypatch.setattr(voice_engine, "transcribe_local_api",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    monkeypatch.setattr(voice_engine, "transcribe",
                        lambda *a, **k: (_ for _ in ()).throw(voice_errors.VoiceError("x")))
    assert voice_engine.transcribe_partial(str(path), "gigaam_v3", "ru") == ""


def test_live_partial_store_roundtrip_and_staleness(voice_env):
    assert voice_store.read_live() is None
    voice_store.write_live("  я ещё говорю  ", started_at=time.time() - 1)
    live = voice_store.read_live()
    assert live["text"] == "я ещё говорю" and live["started_at"] > 0
    data = json.loads(paths.VOICE_LIVE_PATH.read_text(encoding="utf-8"))
    data["updated_at"] = time.time() - voice_store.LIVE_STALE_SECONDS - 1
    paths.VOICE_LIVE_PATH.write_text(json.dumps(data), encoding="utf-8")
    assert voice_store.read_live() is None
    voice_store.write_live("свежо")
    voice_store.clear_live()
    assert voice_store.read_live() is None


def test_daemon_live_partial_job_publishes_when_current(voice_env, monkeypatch):
    class InlineThread:
        def __init__(self, target, args=(), kwargs=None, **kwargs_extra):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(voice_daemon.threading, "Thread", InlineThread)
    monkeypatch.setattr(voice_daemon, "gate_reason", lambda: None)
    monkeypatch.setattr(voice_engine, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice_engine, "resolve_language", lambda: "ru")
    seen = {}

    def fake_partial(path, model, language):
        seen.update(path=path, model=model, language=language)
        return "я ещё говорю"

    monkeypatch.setattr(voice_engine, "transcribe_partial", fake_partial)
    frames = [np.full(voice_audio.BLOCK_FRAMES, 0.03, dtype=np.float32)] * 10
    generation = voice_daemon.next_live_generation()
    voice_daemon.queue_partial_snapshot(frames, time.time() - 0.5, generation)
    live = voice_store.read_live()
    assert live["text"] == "я ещё говорю"
    assert voice_store.read_activity()["text"] == "я ещё говорю"
    assert not seen["path"] or not Path(seen["path"]).exists()
    voice_daemon.invalidate_live()
    assert voice_store.read_live() is None
    voice_daemon.queue_partial_snapshot(frames, time.time(), generation)
    assert voice_store.read_live() is None


def test_transcribe_errors(monkeypatch):
    monkeypatch.setattr(voice_engine, "find_hex", lambda: "hex")
    monkeypatch.setattr(winproc, "run_monitored",
                        lambda *a, **k: (1, "", "model not found"))
    with pytest.raises(voice_errors.VoiceError, match="Hex transcription failed"):
        voice_engine.transcribe("clip.wav", "gigaam_v3", "ru")
    monkeypatch.setattr(winproc, "run_monitored", lambda *a, **k: (0, "  \n", ""))
    with pytest.raises(voice_errors.NoSpeech):
        voice_engine.transcribe("clip.wav", "gigaam_v3", "ru")


def test_state_file_is_cleared_when_stale(voice_env, monkeypatch):
    voice_store.write_activity("listening")
    data = json.loads(paths.VOICE_STATE_PATH.read_text(encoding="utf-8"))
    assert data["mode"] == "listening"
    assert voice_store.read_activity()["mode"] == "listening"
    data["updated_at"] = time.time() - voice_store.STATE_STALE_SECONDS - 5
    paths.VOICE_STATE_PATH.write_text(json.dumps(data), encoding="utf-8")
    assert voice_store.read_activity() is None
    voice_store.clear_activity()
    voice_store.clear_activity()


def test_cleanup_temp_keeps_recent_files_and_removes_stale(voice_env):
    paths.VOICE_TMP_DIR.mkdir(parents=True, exist_ok=True)
    old = paths.VOICE_TMP_DIR / "old.wav"
    recent = paths.VOICE_TMP_DIR / "recent.wav"
    other = paths.VOICE_TMP_DIR / "keep.txt"
    for path in (old, recent, other):
        path.write_bytes(b"x")
    old_time = time.time() - 7200
    os.utime(old, (old_time, old_time))
    voice.cleanup_temp(max_age_seconds=3600)
    assert not old.exists()
    assert recent.exists() and other.exists()
    voice.cleanup_startup()
    assert recent.exists()


def test_status_snapshot(voice_env, monkeypatch):
    monkeypatch.setattr(voice_engine, "find_hex", lambda: r"C:\hex\hex.com")
    monkeypatch.setattr(voice_audio, "open_sd", lambda: FakeSD([]))
    monkeypatch.setattr(voice_tts, "list_tts_voices", lambda: ["Microsoft Irina Desktop - Russian"])
    monkeypatch.setattr(voice_daemon, "daemon_running", lambda: True)
    monkeypatch.setattr(voice_store, "inbox_count", lambda: 2)

    def fake_run(cmd, **kwargs):
        assert "--version" in cmd
        return types.SimpleNamespace(returncode=0, stdout=b"hex 3.9.1\n", stderr=b"")

    monkeypatch.setattr(voice.subprocess, "run", fake_run)
    data = voice.status()
    assert data["hex_version"] == "hex 3.9.1"
    assert data["tts_voices"] == ["Microsoft Irina Desktop - Russian"]
    assert data["microphone"]["name"] == "Fake Mic"
    assert data["output"]["name"] == "Fake Speaker"
    assert data["audio_busy"] is False
    assert data["microphone_muted"] is False
    assert data["daemon_running"] is True
    assert data["inbox_pending"] == 2
    assert data["speech_queue_pending"] == 0
    assert data["speech_worker_running"] is False
    assert data["tts_backend_active"] == "sapi"
    assert data["tts_voice"] == ""
    assert data["tts_backends"]["sapi"]["available"] is True
    assert data["tts_backends"]["silero"]["available"] is False
    assert data["model"] and data["language"]
    assert data["input_error"] is None and data["output_error"] is None
    control_state.MIC_STATE.set_muted(True)
    assert voice.status()["microphone_muted"] is True
    control_state.RATE_STATE.set(4)
    assert voice.status()["tts_rate"] == 4


# -------------------------------------------------------------------- HUD line
def test_voice_hud_line_modes_and_staleness():
    now = time.time()
    assert overlay_render._voice_hud_line(None, now, False) == ""
    assert overlay_render._voice_hud_line({"mode": "ambient", "updated_at": now}, now, False) == "Слушаю…"
    assert overlay_render._voice_hud_line(
        {"mode": "ambient", "text": "привет", "updated_at": now}, now, False) == "Слушаю: привет"
    long_text = "а" * 80
    line = overlay_render._voice_hud_line(
        {"mode": "ambient", "text": long_text, "updated_at": now}, now, False)
    assert line.startswith("Слушаю: …") and len(line) <= len("Слушаю: ") + 48
    assert overlay_render._voice_hud_line({"mode": "listening", "updated_at": now}, now, False) == "Слушаю ответ…"
    assert overlay_render._voice_hud_line({"mode": "transcribing", "updated_at": now}, now, False) == "Распознаю речь…"
    assert overlay_render._voice_hud_line({"mode": "speaking", "text": "Привет",
                                    "updated_at": now}, now, False) == "Говорю: Привет"
    assert overlay_render._voice_hud_line({"mode": "speaking", "updated_at": now}, now, False) == "Говорю…"
    assert overlay_render._voice_hud_line({"mode": "listening", "updated_at": now}, now, True) == ""
    assert overlay_render._voice_hud_line({"mode": "listening",
                                    "updated_at": now - overlay_render.VOICE_STALE_S - 1}, now, False) == ""


def test_hud_render_grows_for_voice_line():
    _, base_buttons, base_h = overlay_render._render_hud_image("AI", "Блокнот", [], 0, 0,
                                                        False, None, None)
    assert [b[4] for b in base_buttons] == ["pause", "close", "mic", "interrupt",
                                           "slower", "faster"]
    _, _, voice_h = overlay_render._render_hud_image("AI", "Блокнот", [], 0, 0, False, None, None,
                                              "Слушаю ответ…")
    assert voice_h == base_h + 16
    _, _, paused_h = overlay_render._render_hud_image("AI", "Блокнот", [], 0, 0, True, None, None,
                                               "Слушаю ответ…")
    assert paused_h == base_h
    _, muted_buttons, muted_h = overlay_render._render_hud_image(
        "AI", "Блокнот", [], 0, 0, False, None, None, "", True)
    assert [b[4] for b in muted_buttons] == ["pause", "close", "mic", "interrupt",
                                             "slower", "faster"]
    assert muted_h == base_h
    _, _, faster_h = overlay_render._render_hud_image(
        "AI", "Блокнот", [], 0, 0, False, None, None, "", False, 3)
    assert faster_h == base_h


# --------------------------------------------------------------- server tools
@pytest.fixture
def server_env(tmp_path, monkeypatch):
    import server
    state = control_state.ControlState(tmp_path / "state.json")
    monkeypatch.setattr(control_state, "STATE", state)
    monkeypatch.setattr(server, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(server, "_touch_activity", lambda: None)
    monkeypatch.setattr(server, "_MAIN_STARTED", True)
    monkeypatch.setattr(server, "_wait_hud_visible", lambda timeout=1.5: True)
    monkeypatch.setattr(server, "_hud_visible", lambda: True)
    monkeypatch.setattr(server.win32api, "GetCursorPos", lambda: (500, 500))
    monkeypatch.setattr(paths, "VOICE_STATE_PATH", tmp_path / "voice.json")
    monkeypatch.setattr(paths, "VOICE_LIVE_PATH", tmp_path / "voice-live.json")
    monkeypatch.setattr(paths, "VOICE_INBOX_PATH", tmp_path / "voice-inbox.json")
    monkeypatch.setattr(paths, "DAEMON_STATUS_PATH", tmp_path / "voice-daemon.json")
    monkeypatch.setattr(paths, "DAEMON_LOG_PATH", tmp_path / "voice-daemon.log")
    monkeypatch.setattr(paths, "VOICE_TMP_DIR", tmp_path / "voice-tmp")
    monkeypatch.setattr(voice_tts, "AUDIO_MUTEX_NAME",
                        f"Local\\WinFrameVoiceToolTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_store, "INBOX_MUTEX_NAME",
                        f"Local\\WinFrameInboxToolTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_daemon, "DAEMON_MUTEX_NAME",
                        f"Local\\WinFrameDaemonToolTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_daemon, "DAEMON_LAUNCH_MUTEX_NAME",
                        f"Local\\WinFrameDaemonLaunchToolTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_daemon, "ensure_daemon", lambda: True)
    monkeypatch.setattr(voice, "MUTED_FLUSH_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(voice_daemon, "TENTATIVE_CAPTURES", [])
    monkeypatch.setattr(paths, "SPEECH_INTERRUPT_PATH",
                        tmp_path / "voice-interrupt.json")
    monkeypatch.setattr(paths, "SPEECH_QUEUE_PATH",
                        tmp_path / "voice-speech-queue.json")
    monkeypatch.setattr(paths, "TTS_CONFIG_PATH", tmp_path / "voice-tts.json")
    monkeypatch.setattr(paths, "TTS_DIR", tmp_path / "tts")
    monkeypatch.setattr(control_state, "TTS_CONFIG_STATE",
                        control_state.TtsConfigState(tmp_path / "voice-tts.json"))
    monkeypatch.setattr(voice_speech, "SPEECH_QUEUE_MUTEX",
                        f"Local\\WinFrameSpeechQueueToolTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_speech, "SPEECH_WORKER_MUTEX",
                        f"Local\\WinFrameSpeechWorkerToolTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_speech, "SPEECH_WORKER_LAUNCH_MUTEX",
                        f"Local\\WinFrameSpeechWorkerLaunchToolTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice_speech, "ensure_worker", lambda: True)
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(paths, "STATE_DIR", state_dir)
    monkeypatch.setattr(paths, "HUD_PATH", state_dir / "hud.json")
    monkeypatch.setattr(paths, "ACTIVITY_PATH", state_dir / "activity.json")
    monkeypatch.setattr(control_state, "MIC_STATE",
                        control_state.MicState(tmp_path / "voice-mute.json"))
    monkeypatch.setattr(control_state, "RATE_STATE",
                        control_state.RateState(tmp_path / "voice-rate.json"))
    return server, state


def test_server_release_control_hides_and_latches(server_env):
    server, state = server_env
    paths.HUD_PATH.write_text("{}", encoding="utf-8")
    paths.VOICE_STATE_PATH.write_text("{}", encoding="utf-8")
    out = server.release_control()
    assert out.startswith("CONTROL_CLOSED:")
    assert state.is_closed() and state.is_paused()
    assert not paths.HUD_PATH.exists()
    assert not paths.VOICE_STATE_PATH.exists()
    assert server.release_control().startswith("CONTROL_CLOSED:")


def test_server_voice_tools_respect_pause_gate(server_env, monkeypatch):
    server, state = server_env
    state.set_paused(True)
    monkeypatch.setattr(voice_tts, "speak", lambda *a, **k: pytest.fail("must not speak"))
    monkeypatch.setattr(voice, "listen", lambda *a, **k: pytest.fail("must not listen"))
    assert server.voice_say("Привет") == server.PAUSED_MSG
    assert server.voice_listen() == server.PAUSED_MSG
    assert server.voice_ask("Привет?") == server.PAUSED_MSG
    assert server.voice_turn("Привет?") == server.PAUSED_MSG


def test_server_voice_tools_success_paths(server_env, monkeypatch):
    server, _ = server_env
    calls = {}
    listen_calls = []

    def fake_speak(text, voice=None, rate=0, stop_check=None):
        calls["say"] = (text, voice, rate)
        calls["spoke_at"] = time.time()
        assert stop_check() is None

    def fake_listen_message(timeout_seconds=20.0, stop_check=None, min_created_at=None):
        listen_calls.append((timeout_seconds, min_created_at))
        assert stop_check() is None
        return {"text": "да, нарисуй", "created_at": time.time(), "duration": 1.0}

    monkeypatch.setattr(voice_tts, "speak", fake_speak)
    monkeypatch.setattr(voice, "listen_message", fake_listen_message)
    monkeypatch.setattr(server.time, "sleep", lambda seconds: None)
    assert server.voice_say("  Привет  ", voice="Irina", rate=1) == "SPOKEN: Привет"
    assert calls["say"] == ("Привет", "Irina", 1)
    out = server.voice_listen(10)
    assert out.startswith("USER_SAID: да, нарисуй\nTIMING: age_seconds=")
    assert "said_at=" in out
    assert listen_calls[0][0] == 10.0 and listen_calls[0][1] is not None
    out = server.voice_ask("Нарисовать цветок?")
    assert out.startswith("USER_SAID: да, нарисуй\nTIMING: age_seconds=")
    assert listen_calls[1][0] == 20.0 and listen_calls[1][1] is not None
    # Speech captured while TTS was still playing counts as a fresh reply.
    assert listen_calls[1][1] <= calls["spoke_at"]


def test_server_voice_listen_fresh_only_vs_include_queued(server_env, monkeypatch):
    server, _ = server_env
    now = time.time()
    seen = []

    def fake_listen_message(timeout_seconds=20.0, stop_check=None, min_created_at=None):
        seen.append(min_created_at)
        if min_created_at is None:
            return {"text": "старое", "created_at": now - 30.0, "duration": 1.0}
        return {"text": "новое", "created_at": now, "duration": 0.5}

    monkeypatch.setattr(voice, "listen_message", fake_listen_message)
    fresh = server.voice_listen(5)
    assert fresh.startswith("USER_SAID: новое\nTIMING: age_seconds=")
    assert seen[0] is not None
    queued = server.voice_listen(5, include_queued=True)
    assert queued.startswith("USER_SAID: старое\nTIMING: age_seconds=")
    assert seen[1] is None
    age_text = queued.split("age_seconds=", 1)[1].split(",", 1)[0]
    assert float(age_text) >= 29.0


def test_server_voice_set_voice_switches_installed_backend(server_env, monkeypatch):
    server, _ = server_env
    monkeypatch.setattr(voice_tts, "list_tts_voices",
                        lambda: ["Microsoft Irina Desktop - Russian"])
    data = json.loads(server.voice_set_voice("sapi"))
    assert data == {"backend": "sapi", "voice": "",
                    "available_voices": ["Microsoft Irina Desktop - Russian"]}
    assert server.voice_set_voice("nope").startswith("error: unknown TTS backend")
    assert "install_voice.py" in server.voice_set_voice("silero", "baya")
    _install_fake_silero()
    data = json.loads(server.voice_set_voice("silero", "xenia"))
    assert data["backend"] == "silero" and data["voice"] == "xenia"
    assert "baya" in data["available_voices"]
    assert control_state.TTS_CONFIG_STATE.get() == {
        "backend": "silero", "voice": "xenia"}
    data = json.loads(server.voice_set_voice("silero"))
    assert data["voice"] == "baya"


def test_server_voice_status_reports_installed_neural_backend(server_env, monkeypatch):
    server, _ = server_env
    _install_fake_silero()
    control_state.TTS_CONFIG_STATE.set("silero", "baya")
    monkeypatch.setattr(voice_tts, "list_tts_voices", lambda: ["Irina"])
    monkeypatch.setattr(voice_engine, "find_hex", lambda: "hex")
    monkeypatch.setattr(voice_audio, "open_sd", lambda: FakeSD([]))
    data = json.loads(server.voice_status())
    assert data["tts_backend_active"] == "silero"
    assert data["tts_voice"] == "baya"
    assert "baya" in data["tts_voices"]
    assert data["tts_backends"]["silero"]["available"] is True
    assert data["tts_backends"]["sapi"]["voices"] == ["Irina"]


def test_server_voice_say_wait_false_queues_without_speaking(server_env, monkeypatch):
    server, _ = server_env
    spoken = []
    queued = []
    monkeypatch.setattr(voice_tts, "speak", lambda *a, **k: spoken.append(1))

    def fake_enqueue(text, voice=None, rate=None):
        queued.append((text, voice, rate))
        return {"id": "1", "text": text, "voice": voice or "", "rate": rate}

    monkeypatch.setattr(voice_speech, "enqueue", fake_enqueue)
    monkeypatch.setattr(voice_speech, "queue_count", lambda: len(queued))
    out = server.voice_say("  Привет  ", voice="Irina", rate=2, wait=False)
    assert out == "QUEUED: Привет"
    assert queued == [("Привет", "Irina", 2)]
    assert spoken == []


def test_server_voice_say_default_rate_is_user_setting(server_env, monkeypatch):
    server, _ = server_env
    seen = []

    def fake_speak(text, voice=None, rate=None, stop_check=None):
        seen.append((text, rate))
        assert stop_check() is None

    monkeypatch.setattr(voice_tts, "speak", fake_speak)
    assert server.voice_say("Привет") == "SPOKEN: Привет"
    assert seen == [("Привет", None)]


def test_server_voice_turn_returns_recent_queued_without_speaking(server_env, monkeypatch):
    server, _ = server_env
    spoken = []
    monkeypatch.setattr(voice_tts, "speak", lambda *a, **k: spoken.append(1))
    voice_store.inbox_add("первая часть", 1.0)
    voice_store.inbox_add("вторая часть", 1.0)
    with voice_store.inbox_lock():
        messages = voice_store.inbox_read_unlocked()
        messages.insert(0, {"id": "old", "text": "старое",
                            "created_at": time.time() - 30.0, "duration": 0.5})
        voice_store.inbox_write_unlocked(messages)
    out = server.voice_turn(say="Не должно звучать", timeout_seconds=10)
    assert out.startswith("USER_SAID: первая часть вторая часть\nTIMING: age_seconds=")
    assert spoken == []
    remaining = voice_store.inbox_pop(consume=True, all_messages=True)
    assert [m["text"] for m in remaining] == ["старое"]


def test_server_voice_turn_returns_recent_even_when_muted(server_env, monkeypatch):
    server, _ = server_env
    control_state.MIC_STATE.set_muted(True)
    voice_store.inbox_add("сказал до выключения", 1.0)
    monkeypatch.setattr(voice_tts, "speak", lambda *a, **k: pytest.fail("must not speak"))
    out = server.voice_turn("Вопрос?")
    assert out.startswith("USER_SAID: сказал до выключения\nTIMING: age_seconds=")


def test_server_voice_turn_waits_while_live_partial_active(server_env, monkeypatch):
    server, _ = server_env
    voice_store.write_live("ещё говорю")
    seen = {}

    def fake_listen_message(timeout_seconds=20.0, stop_check=None, min_created_at=None):
        seen.update(timeout_seconds=timeout_seconds, min_created_at=min_created_at)
        return {"text": "договорил", "created_at": time.time(), "duration": 1.0}

    monkeypatch.setattr(voice, "listen_message", fake_listen_message)
    monkeypatch.setattr(voice_tts, "speak", lambda *a, **k: pytest.fail("must not speak"))
    out = server.voice_turn(say="Не перебивай", timeout_seconds=12)
    assert out.startswith("USER_SAID: договорил\nTIMING: age_seconds=")
    assert seen["timeout_seconds"] == 12.0 and seen["min_created_at"] is not None


def test_server_voice_turn_speaks_then_listens_within_turn_window(server_env, monkeypatch):
    server, _ = server_env
    calls = {}

    def fake_speak(text, voice=None, rate=None, stop_check=None):
        calls["say"] = (text, voice, rate)
        calls["spoke_at"] = time.time()
        assert stop_check() is None

    def fake_listen_message(timeout_seconds=20.0, stop_check=None, min_created_at=None):
        calls["listen"] = (timeout_seconds, min_created_at)
        return {"text": "ответ", "created_at": time.time(), "duration": 1.0}

    monkeypatch.setattr(voice_tts, "speak", fake_speak)
    monkeypatch.setattr(voice, "listen_message", fake_listen_message)
    monkeypatch.setattr(server.time, "sleep", lambda seconds: None)
    out = server.voice_turn("Вопрос?", timeout_seconds=10, voice="Irina", rate=1)
    assert out.startswith("USER_SAID: ответ\nTIMING: age_seconds=")
    assert calls["say"] == ("Вопрос?", "Irina", 1)
    assert calls["listen"][0] == 10.0
    assert calls["listen"][1] <= calls["spoke_at"]


def test_server_voice_turn_listen_only_skips_speech(server_env, monkeypatch):
    server, _ = server_env
    monkeypatch.setattr(voice_tts, "speak", lambda *a, **k: pytest.fail("must not speak"))
    monkeypatch.setattr(
        voice, "listen_message",
        lambda timeout_seconds=20.0, stop_check=None, min_created_at=None: {
            "text": "слушаю", "created_at": time.time(), "duration": 0.5})
    out = server.voice_turn(timeout_seconds=5)
    assert out.startswith("USER_SAID: слушаю\nTIMING: age_seconds=")


def test_server_voice_turn_validates_timeout_before_speaking(server_env, monkeypatch):
    server, _ = server_env
    spoken = []
    monkeypatch.setattr(voice_tts, "speak", lambda *a, **k: spoken.append(1))
    out = server.voice_turn("Вопрос?", timeout_seconds=1)
    assert out.startswith("error: timeout_seconds")
    assert spoken == []
    control_state.MIC_STATE.set_muted(True)
    out = server.voice_turn("Вопрос?", timeout_seconds=10)
    assert out.startswith("MIC_MUTED:")


def test_server_voice_turn_returns_interrupting_speech(server_env, monkeypatch):
    server, _ = server_env

    def interrupted(*a, **k):
        raise voice_errors.VoiceInterrupted()

    calls = []

    def fake_listen_message(timeout_seconds=20.0, stop_check=None, min_created_at=None):
        calls.append((timeout_seconds, min_created_at))
        return {"text": "подожди", "created_at": time.time(), "duration": 1.0}

    monkeypatch.setattr(voice_tts, "speak", interrupted)
    monkeypatch.setattr(voice, "listen_message", fake_listen_message)
    out = server.voice_turn("Вопрос?", timeout_seconds=10)
    assert out.startswith("USER_SAID: подожди\nTIMING: age_seconds=")
    assert calls and calls[0][0] == 10.0 and calls[0][1] is not None


def test_server_voice_turn_manual_stop_does_not_wait(server_env, monkeypatch):
    server, _ = server_env

    def interrupted(*a, **k):
        raise voice_errors.VoiceInterrupted("speech was stopped by the user", source="manual")

    monkeypatch.setattr(voice_tts, "speak", interrupted)
    monkeypatch.setattr(voice, "listen_message",
                        lambda *a, **k: pytest.fail("must not listen"))
    out = server.voice_turn("Вопрос?")
    assert out.startswith("VOICE_INTERRUPTED:")


def test_server_voice_inbox_tool(server_env, monkeypatch):
    server, _ = server_env
    now = time.time()
    captured = {}

    def fake_inbox(timeout_seconds=0.0, consume=True, stop_check=None):
        captured.update(timeout_seconds=timeout_seconds, consume=consume)
        assert stop_check() is None
        return [{"text": "первое", "created_at": now - 2.5, "duration": 1.0},
                {"text": "второе", "created_at": now, "duration": 0.5}]

    monkeypatch.setattr(voice, "inbox", fake_inbox)
    data = json.loads(server.voice_inbox(timeout_seconds=0, consume=False))
    assert [m["text"] for m in data["messages"]] == ["первое", "второе"]
    assert data["messages"][0]["age_seconds"] >= 2.4
    assert data["messages"][0]["said_at"] != "unknown"
    assert data["messages"][1]["said_at"] != "unknown"
    assert data["microphone_muted"] is False
    assert data["live"] is None
    assert captured == {"timeout_seconds": 0.0, "consume": False}
    voice_store.write_live("я ещё говорю")
    data = json.loads(server.voice_inbox())
    assert data["live"]["text"] == "я ещё говорю"
    assert data["live"]["age_seconds"] >= 0.0
    assert data["live"]["said_at"] != "unknown"
    control_state.MIC_STATE.set_muted(True)
    assert json.loads(server.voice_inbox())["microphone_muted"] is True


def test_server_voice_ask_returns_interrupting_speech(server_env, monkeypatch):
    server, _ = server_env

    def interrupted(*a, **k):
        raise voice_errors.VoiceInterrupted()

    calls = []

    def fake_listen_message(timeout_seconds=20.0, stop_check=None, min_created_at=None):
        calls.append((timeout_seconds, min_created_at))
        return {"text": "подожди, я не то спросил", "created_at": time.time(),
                "duration": 1.0}

    monkeypatch.setattr(voice_tts, "speak", interrupted)
    monkeypatch.setattr(voice, "listen_message", fake_listen_message)
    out = server.voice_ask("Вопрос?", timeout_seconds=10)
    assert out.startswith("USER_SAID: подожди, я не то спросил\nTIMING: age_seconds=")
    assert calls and calls[0][0] == 10.0 and calls[0][1] is not None


def test_server_voice_say_reports_interruption(server_env, monkeypatch):
    server, _ = server_env

    def interrupted(*a, **k):
        raise voice_errors.VoiceInterrupted()

    monkeypatch.setattr(voice_tts, "speak", interrupted)
    out = server.voice_say("Длинная фраза")
    assert out.startswith("VOICE_INTERRUPTED:")
    assert "voice_inbox" in out


def test_server_voice_ask_manual_stop_does_not_wait(server_env, monkeypatch):
    server, _ = server_env

    def interrupted(*a, **k):
        raise voice_errors.VoiceInterrupted("speech was stopped by the user", source="manual")

    listened = []
    monkeypatch.setattr(voice_tts, "speak", interrupted)
    monkeypatch.setattr(voice, "listen_message",
                        lambda *a, **k: listened.append(1) or {"text": "x", "created_at": time.time()})
    out = server.voice_ask("Вопрос?")
    assert out.startswith("VOICE_INTERRUPTED:")
    assert listened == []


def test_server_voice_tool_outcomes(server_env, monkeypatch):
    server, _ = server_env

    def abort(*a, **k):
        raise voice_errors.VoiceAborted("paused by user")

    monkeypatch.setattr(voice_tts, "speak", abort)
    out = server.voice_say("Привет")
    assert out.startswith("VOICE_ABORTED: paused by user")
    assert "Stop and wait" in out
    listed = []
    monkeypatch.setattr(voice, "listen_message",
                        lambda *a, **k: listed.append(1) or {"text": "no", "created_at": time.time()})
    out = server.voice_ask("Вопрос?")
    assert out.startswith("VOICE_ABORTED: paused by user")
    assert listed == []

    def no_speech(*a, **k):
        raise voice_errors.NoSpeech()

    monkeypatch.setattr(voice, "listen_message", no_speech)
    monkeypatch.setattr(voice_tts, "speak", lambda *a, **k: None)
    assert server.voice_listen().startswith("NO_SPEECH:")
    assert server.voice_ask("Вопрос?").startswith("NO_SPEECH:")

    def broken(*a, **k):
        raise voice_errors.VoiceError("Hex is not installed")

    monkeypatch.setattr(voice, "listen_message", broken)
    assert server.voice_listen() == "error: Hex is not installed"
    monkeypatch.setattr(voice_tts, "speak", broken)
    assert server.voice_say("Привет") == "error: Hex is not installed"


def test_server_voice_stop_reason(server_env, monkeypatch):
    server, state = server_env
    assert server._voice_stop_reason() is None
    state.set_paused(True)
    assert server._voice_stop_reason() == "paused by the user"
    state.close_access()
    assert server._voice_stop_reason() == "access closed by the user"
    state.reopen()
    monkeypatch.setattr(server, "_hud_visible", lambda: False)
    assert server._voice_stop_reason() == "the HUD is not visible"
    monkeypatch.setattr(server, "_hud_visible", lambda: True)
    server._confirm_pending.set()
    try:
        assert server._voice_stop_reason() == "a permission dialog is open"
    finally:
        server._confirm_pending.clear()


def test_voice_status_tool_works_while_paused(server_env, monkeypatch):
    server, state = server_env
    state.set_paused(True)
    monkeypatch.setattr(voice, "status", lambda: {"model": "gigaam_v3"})
    monkeypatch.setattr(server, "_hud_visible", lambda: True)
    data = json.loads(server.voice_status())
    assert data["model"] == "gigaam_v3"
    assert data["control_paused"] is True
    assert data["access_closed"] is False
    assert data["microphone_muted"] is False
    assert data["tts_rate"] == 0
    assert data["hud_visible"] is True
    control_state.MIC_STATE.set_muted(True)
    control_state.RATE_STATE.set(3)
    info = json.loads(server.voice_status())
    assert info["microphone_muted"] is True
    assert info["tts_rate"] == 3
    status = json.loads(server.control_status())
    assert status["microphone_muted"] is True
    assert status["tts_rate"] == 3


def test_server_microphone_mute_is_separate_from_pause(server_env, monkeypatch):
    server, _ = server_env
    control_state.MIC_STATE.set_muted(True)
    spoken = []
    monkeypatch.setattr(voice_tts, "speak",
                        lambda text, **k: spoken.append(text))
    monkeypatch.setattr(voice_audio, "open_sd", lambda: pytest.fail("must not open audio"))
    assert server.voice_say("Привет") == "SPOKEN: Привет"
    assert spoken == ["Привет"]
    out = server.voice_listen()
    assert out.startswith("MIC_MUTED:")
    assert "Ctrl+Alt+M" in out
    out = server.voice_ask("Вопрос?")
    assert out.startswith("MIC_MUTED:")
    assert spoken == ["Привет"]  # voice_ask does not speak when the mic is muted
    control_state.MIC_STATE.set_muted(False)


def test_mic_state_persists_toggles_and_fails_safe(tmp_path):
    path = tmp_path / "voice-mute.json"
    state = control_state.MicState(path)
    assert state.is_muted() is False
    assert state.toggle() is True
    assert control_state.MicState(path).is_muted() is True
    state.set_muted(False)
    assert control_state.MicState(path).is_muted() is False
    path.write_text("{broken", encoding="utf-8")
    stamp = time.time() + 5
    os.utime(path, (stamp, stamp))
    assert control_state.MicState(path).is_muted() is True


def test_overlay_mic_button_toggles_mic_state(voice_env):
    fake = types.SimpleNamespace(_mic_state=control_state.MIC_STATE, _hud_dirty=False)
    overlay.ClaudeCursor._do_action(fake, "mic")
    assert fake._hud_dirty is True
    assert control_state.MIC_STATE.is_muted() is True
    fake._hud_dirty = False
    overlay.ClaudeCursor._do_action(fake, "mic")
    assert control_state.MIC_STATE.is_muted() is False
    assert fake._hud_dirty is True


def test_overlay_speed_buttons_adjust_persisted_rate(voice_env):
    fake = types.SimpleNamespace(_rate_state=control_state.RATE_STATE, _hud_dirty=False)
    overlay.ClaudeCursor._do_action(fake, "faster")
    assert fake._hud_dirty is True and control_state.RATE_STATE.get() == 1
    overlay.ClaudeCursor._do_action(fake, "slower")
    overlay.ClaudeCursor._do_action(fake, "slower")
    assert control_state.RATE_STATE.get() == -1


def test_overlay_interrupt_button_requests_speech_stop(voice_env):
    fake = types.SimpleNamespace(_hud_dirty=False)
    overlay.ClaudeCursor._do_action(fake, "interrupt")
    assert fake._hud_dirty is True
    assert paths.SPEECH_INTERRUPT_PATH.exists()
    data = json.loads(paths.SPEECH_INTERRUPT_PATH.read_text(encoding="utf-8"))
    assert data["at"] > 0


def test_close_runtime_files_clears_voice_marker(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    for name in ("hud.json", "activity.json", "voice.json", "unrelated.txt",
                 "voice-mute.json", "voice-live.json", "voice-speech-queue.json"):
        (state_dir / name).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(paths, "HUD_PATH", state_dir / "hud.json")
    monkeypatch.setattr(paths, "ACTIVITY_PATH", state_dir / "activity.json")
    monkeypatch.setattr(paths, "VOICE_STATE_PATH", state_dir / "voice.json")
    monkeypatch.setattr(paths, "VOICE_LIVE_PATH", state_dir / "voice-live.json")
    monkeypatch.setattr(paths, "SPEECH_QUEUE_PATH", state_dir / "voice-speech-queue.json")
    control_state.clear_runtime_files()
    assert not (state_dir / "hud.json").exists()
    assert not (state_dir / "activity.json").exists()
    assert not (state_dir / "voice.json").exists()
    assert not (state_dir / "voice-live.json").exists()
    assert not (state_dir / "voice-speech-queue.json").exists()
    assert (state_dir / "unrelated.txt").exists()
    assert (state_dir / "voice-mute.json").exists()
