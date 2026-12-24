import json
import os
import sys
import time
import types
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
import pytest

import killswitch
import overlay
import voice


@pytest.fixture
def voice_env(tmp_path, monkeypatch):
    monkeypatch.setattr(voice, "VOICE_STATE_PATH", tmp_path / "voice.json")
    monkeypatch.setattr(voice, "TMP_DIR", tmp_path / "voice-tmp")
    monkeypatch.setattr(voice, "_AUDIO_MUTEX_NAME",
                        f"Local\\WinFrameVoiceTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(killswitch, "MIC_STATE",
                        killswitch.MicState(tmp_path / "voice-mute.json"))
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
        self.silence = np.zeros(voice.BLOCK_FRAMES, dtype=np.float32)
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


def _blocks(spec):
    out = []
    for rms, count in spec:
        out.extend([np.full(voice.BLOCK_FRAMES, rms, dtype=np.float32)] * count)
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
    assert voice.resolve_model() == "whisper_large_v3_turbo"
    assert voice.resolve_language() == "en"
    monkeypatch.setenv("WINFRAME_VOICE_MODEL", "gigaam_v3")
    monkeypatch.setenv("WINFRAME_VOICE_LANGUAGE", "ru")
    assert voice.resolve_model() == "gigaam_v3"
    assert voice.resolve_language() == "ru"
    assert voice.resolve_model("parakeet_v3") == "parakeet_v3"
    assert voice.resolve_language("ru-RU") == "ru-RU"


def test_resolve_config_falls_back_and_validates(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "missing"))
    monkeypatch.delenv("WINFRAME_VOICE_MODEL", raising=False)
    monkeypatch.delenv("WINFRAME_VOICE_LANGUAGE", raising=False)
    assert voice.resolve_model() == "gigaam_v3"
    assert voice.resolve_language() == "ru"
    for bad in ("--help", "-m", "bad model", "x" * 60, ""):
        with pytest.raises(voice.VoiceError):
            voice.resolve_model(bad) if bad else voice._validate_model(bad)
    for bad in ("--language", "r u", "ru_RU", "r"):
        with pytest.raises(voice.VoiceError):
            voice.resolve_language(bad)


def test_speak_validation(voice_env):
    with pytest.raises(voice.VoiceError):
        voice.speak("")
    with pytest.raises(voice.VoiceError):
        voice.speak("x" * (voice.MAX_SPEAK_CHARS + 1))
    with pytest.raises(voice.VoiceError):
        voice.speak("ok", rate=11)
    with pytest.raises(voice.VoiceError):
        voice.speak("ok", voice="bad\nname")


# -------------------------------------------------------------------- speaking
def test_speak_runs_worker_writes_state_and_clears_it(voice_env, monkeypatch):
    seen = {}

    def fake_run_tts(text, voice_name, rate, stop_check=None):
        state = json.loads(voice.VOICE_STATE_PATH.read_text(encoding="utf-8"))
        seen.update(text=text, voice=voice_name, rate=rate, state=state)

    monkeypatch.setattr(voice, "_run_tts", fake_run_tts)
    voice.speak("  Привет, мир  ", voice="Irina", rate=2)
    assert seen["text"] == "Привет, мир"
    assert seen["voice"] == "Irina" and seen["rate"] == 2
    assert seen["state"]["mode"] == "speaking"
    assert seen["state"]["text"] == "Привет, мир"
    assert not voice.VOICE_STATE_PATH.exists()


def test_speak_abort_clears_state(voice_env, monkeypatch):
    def fake_run_tts(*args, **kwargs):
        raise voice.VoiceAborted("paused by user")

    monkeypatch.setattr(voice, "_run_tts", fake_run_tts)
    with pytest.raises(voice.VoiceAborted, match="paused by user"):
        voice.speak("Привет")
    assert not voice.VOICE_STATE_PATH.exists()


def test_speak_stop_before_lock(voice_env, monkeypatch):
    called = []
    monkeypatch.setattr(voice, "_run_tts", lambda *a, **k: called.append(1))
    with pytest.raises(voice.VoiceAborted, match="access closed"):
        voice.speak("Привет", stop_check=lambda: "access closed by the user")
    assert called == []
    assert not voice.VOICE_STATE_PATH.exists()


def test_audio_lock_is_exclusive_and_released(voice_env):
    with voice.audio_lock():
        assert voice.audio_lock_busy()
        with pytest.raises(voice.VoiceError, match="already in use"):
            voice.speak("Привет")
    assert not voice.audio_lock_busy()
    with voice.audio_lock():
        assert voice.audio_lock_busy()


# ------------------------------------------------------------------- listening
def test_listen_records_vad_transcribes_and_cleans_up(voice_env, monkeypatch):
    fake = FakeSD(_blocks([(0.0, 3), (0.03, 6), (0.0, 20)]))
    monkeypatch.setattr(voice, "_sd", lambda: fake)
    seen = {}

    def fake_transcribe(path, model, language, stop_check=None):
        seen["path"] = path
        seen["model"] = model
        seen["language"] = language
        seen["mode"] = voice.read_state()["mode"]
        assert Path(path).exists()
        with wave.open(path, "rb") as wav:
            seen["duration"] = wav.getnframes() / wav.getframerate()
            assert wav.getframerate() == voice.SAMPLE_RATE
        return "нарисуй цветок"

    monkeypatch.setattr(voice, "_transcribe", fake_transcribe)
    text = voice.listen(timeout_seconds=3, silence_seconds=0.4)
    assert text == "нарисуй цветок"
    assert seen["model"] == "gigaam_v3" and seen["language"] == "ru"
    assert seen["mode"] == "transcribing"
    assert 0.6 <= seen["duration"] < 2.0
    assert fake.streams[0].closed
    assert not voice.VOICE_STATE_PATH.exists()
    assert list(voice.TMP_DIR.glob("*.wav")) == []


def test_listen_no_speech_raises_and_releases_mic(voice_env, monkeypatch):
    fake = FakeSD([])
    monkeypatch.setattr(voice, "_sd", lambda: fake)
    called = []
    monkeypatch.setattr(voice, "_transcribe", lambda *a, **k: called.append(1) or "text")
    with pytest.raises(voice.NoSpeech):
        voice.listen(timeout_seconds=3, silence_seconds=0.4)
    assert called == []
    assert fake.reads == int(3 / (voice.BLOCK_FRAMES / voice.SAMPLE_RATE))
    assert fake.streams[0].closed
    assert not voice.VOICE_STATE_PATH.exists()
    assert list(voice.TMP_DIR.glob("*.wav")) == []


def test_listen_abort_closes_stream_and_deletes_wav(voice_env, monkeypatch):
    fake = FakeSD([])
    monkeypatch.setattr(voice, "_sd", lambda: fake)
    monkeypatch.setattr(voice, "_transcribe", lambda *a, **k: "never")

    def stop():
        return "paused by user" if fake.reads >= 3 else None

    with pytest.raises(voice.VoiceAborted, match="paused by user"):
        voice.listen(timeout_seconds=3, silence_seconds=0.4, stop_check=stop)
    assert fake.streams[0].closed
    assert not voice.VOICE_STATE_PATH.exists()
    assert list(voice.TMP_DIR.glob("*.wav")) == []


def test_listen_validation(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "_sd", lambda: pytest.fail("must not open audio"))
    for kwargs in ({"timeout_seconds": 2}, {"timeout_seconds": 121},
                   {"silence_seconds": 0.1}, {"silence_seconds": 6},
                   {"timeout_seconds": float("nan")}, {"language": "bad lang"},
                   {"model": "--x"}):
        with pytest.raises(voice.VoiceError):
            voice.listen(**kwargs)


def test_listen_refuses_when_microphone_muted(voice_env, monkeypatch):
    killswitch.MIC_STATE.set_muted(True)
    monkeypatch.setattr(voice, "_sd", lambda: pytest.fail("must not open audio"))
    with pytest.raises(voice.MicMuted):
        voice.listen(timeout_seconds=3, silence_seconds=0.4)
    assert not voice.VOICE_STATE_PATH.exists()


def test_muting_mid_recording_aborts_and_releases_mic(voice_env, monkeypatch):
    fake = FakeSD([])
    monkeypatch.setattr(voice, "_sd", lambda: fake)
    monkeypatch.setattr(voice, "_transcribe", lambda *a, **k: "never")

    def mute_after_three_blocks():
        if fake.reads >= 3:
            killswitch.MIC_STATE.set_muted(True)
        return None

    with pytest.raises(voice.MicMuted):
        voice.listen(timeout_seconds=3, silence_seconds=0.4,
                     stop_check=mute_after_three_blocks)
    assert fake.streams[0].closed
    assert not voice.VOICE_STATE_PATH.exists()
    assert list(voice.TMP_DIR.glob("*.wav")) == []


def test_transcribe_builds_hex_command(monkeypatch):
    monkeypatch.setattr(voice, "_find_hex", lambda: r"C:\hex\hex.com")
    captured = {}

    def fake_run(cmd, *, timeout, stop_check=None, input_bytes=None):
        captured.update(cmd=cmd, timeout=timeout)
        return 0, "  Привет, мир.\n", ""

    monkeypatch.setattr(voice, "_run_monitored", fake_run)
    assert voice._transcribe("clip.wav", "gigaam_v3", "ru") == "Привет, мир."
    assert captured["cmd"] == [
        r"C:\hex\hex.com", "transcribe", "clip.wav", "--model", "gigaam_v3",
        "--language", "ru"]
    assert captured["timeout"] == voice.TRANSCRIBE_TIMEOUT_SECONDS


def test_transcribe_errors(monkeypatch):
    monkeypatch.setattr(voice, "_find_hex", lambda: "hex")
    monkeypatch.setattr(voice, "_run_monitored",
                        lambda *a, **k: (1, "", "model not found"))
    with pytest.raises(voice.VoiceError, match="Hex transcription failed"):
        voice._transcribe("clip.wav", "gigaam_v3", "ru")
    monkeypatch.setattr(voice, "_run_monitored", lambda *a, **k: (0, "  \n", ""))
    with pytest.raises(voice.NoSpeech):
        voice._transcribe("clip.wav", "gigaam_v3", "ru")


def test_state_file_is_cleared_when_stale(voice_env, monkeypatch):
    voice._write_state("listening")
    data = json.loads(voice.VOICE_STATE_PATH.read_text(encoding="utf-8"))
    assert data["mode"] == "listening"
    assert voice.read_state()["mode"] == "listening"
    data["updated_at"] = time.time() - voice.STATE_STALE_SECONDS - 5
    voice.VOICE_STATE_PATH.write_text(json.dumps(data), encoding="utf-8")
    assert voice.read_state() is None
    voice.clear_state()
    voice.clear_state()


def test_cleanup_temp_keeps_recent_files_and_removes_stale(voice_env):
    voice.TMP_DIR.mkdir(parents=True, exist_ok=True)
    old = voice.TMP_DIR / "old.wav"
    recent = voice.TMP_DIR / "recent.wav"
    other = voice.TMP_DIR / "keep.txt"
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
    monkeypatch.setattr(voice, "_find_hex", lambda: r"C:\hex\hex.com")
    monkeypatch.setattr(voice, "_sd", lambda: FakeSD([]))
    monkeypatch.setattr(voice, "_list_tts_voices", lambda: ["Microsoft Irina Desktop - Russian"])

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
    assert data["model"] and data["language"]
    assert data["input_error"] is None and data["output_error"] is None
    killswitch.MIC_STATE.set_muted(True)
    assert voice.status()["microphone_muted"] is True


# -------------------------------------------------------------------- HUD line
def test_voice_hud_line_modes_and_staleness():
    now = time.time()
    assert overlay._voice_hud_line(None, now, False) == ""
    assert overlay._voice_hud_line({"mode": "listening", "updated_at": now}, now, False) == "Слушаю ответ…"
    assert overlay._voice_hud_line({"mode": "transcribing", "updated_at": now}, now, False) == "Распознаю речь…"
    assert overlay._voice_hud_line({"mode": "speaking", "text": "Привет",
                                    "updated_at": now}, now, False) == "Говорю: Привет"
    assert overlay._voice_hud_line({"mode": "speaking", "updated_at": now}, now, False) == "Говорю…"
    assert overlay._voice_hud_line({"mode": "listening", "updated_at": now}, now, True) == ""
    assert overlay._voice_hud_line({"mode": "listening",
                                    "updated_at": now - overlay.VOICE_STALE_S - 1}, now, False) == ""


def test_hud_render_grows_for_voice_line():
    _, base_buttons, base_h = overlay._render_hud_image("AI", "Блокнот", [], 0, 0,
                                                        False, None, None)
    assert [b[4] for b in base_buttons] == ["pause", "close", "mic"]
    _, _, voice_h = overlay._render_hud_image("AI", "Блокнот", [], 0, 0, False, None, None,
                                              "Слушаю ответ…")
    assert voice_h == base_h + 16
    _, _, paused_h = overlay._render_hud_image("AI", "Блокнот", [], 0, 0, True, None, None,
                                               "Слушаю ответ…")
    assert paused_h == base_h
    _, muted_buttons, muted_h = overlay._render_hud_image(
        "AI", "Блокнот", [], 0, 0, False, None, None, "", True)
    assert [b[4] for b in muted_buttons] == ["pause", "close", "mic"]
    assert muted_h == base_h


# --------------------------------------------------------------- server tools
@pytest.fixture
def server_env(tmp_path, monkeypatch):
    import server
    state = killswitch.ControlState(tmp_path / "state.json")
    monkeypatch.setattr(killswitch, "STATE", state)
    monkeypatch.setattr(server, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(server, "_touch_activity", lambda: None)
    monkeypatch.setattr(server, "_MAIN_STARTED", True)
    monkeypatch.setattr(server, "_wait_hud_visible", lambda timeout=1.5: True)
    monkeypatch.setattr(server, "_hud_visible", lambda: True)
    monkeypatch.setattr(server.win32api, "GetCursorPos", lambda: (500, 500))
    monkeypatch.setattr(voice, "VOICE_STATE_PATH", tmp_path / "voice.json")
    monkeypatch.setattr(voice, "TMP_DIR", tmp_path / "voice-tmp")
    monkeypatch.setattr(voice, "_AUDIO_MUTEX_NAME",
                        f"Local\\WinFrameVoiceToolTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(killswitch, "MIC_STATE",
                        killswitch.MicState(tmp_path / "voice-mute.json"))
    return server, state


def test_server_voice_tools_respect_pause_gate(server_env, monkeypatch):
    server, state = server_env
    state.set_paused(True)
    monkeypatch.setattr(server.voice_io, "speak", lambda *a, **k: pytest.fail("must not speak"))
    monkeypatch.setattr(server.voice_io, "listen", lambda *a, **k: pytest.fail("must not listen"))
    assert server.voice_say("Привет") == server.PAUSED_MSG
    assert server.voice_listen() == server.PAUSED_MSG
    assert server.voice_ask("Привет?") == server.PAUSED_MSG


def test_server_voice_tools_success_paths(server_env, monkeypatch):
    server, _ = server_env
    calls = {}

    def fake_speak(text, voice=None, rate=0, stop_check=None):
        calls["say"] = (text, voice, rate)
        assert stop_check() is None

    def fake_listen(timeout_seconds=20.0, silence_seconds=1.2,
                    language=None, model=None, stop_check=None):
        calls["listen"] = (timeout_seconds, silence_seconds, language, model)
        assert stop_check() is None
        return "да, нарисуй"

    monkeypatch.setattr(server.voice_io, "speak", fake_speak)
    monkeypatch.setattr(server.voice_io, "listen", fake_listen)
    monkeypatch.setattr(server.time, "sleep", lambda seconds: None)
    assert server.voice_say("  Привет  ", voice="Irina", rate=1) == "SPOKEN: Привет"
    assert calls["say"] == ("Привет", "Irina", 1)
    assert server.voice_listen(10, 1.0, "ru", "gigaam_v3") == "USER_SAID: да, нарисуй"
    assert calls["listen"] == (10.0, 1.0, "ru", "gigaam_v3")
    assert server.voice_ask("Нарисовать цветок?") == "USER_SAID: да, нарисуй"


def test_server_voice_tool_outcomes(server_env, monkeypatch):
    server, _ = server_env

    def abort(*a, **k):
        raise voice.VoiceAborted("paused by user")

    monkeypatch.setattr(server.voice_io, "speak", abort)
    out = server.voice_say("Привет")
    assert out.startswith("VOICE_ABORTED: paused by user")
    assert "Stop and wait" in out
    listed = []
    monkeypatch.setattr(server.voice_io, "listen", lambda *a, **k: listed.append(1) or "no")
    out = server.voice_ask("Вопрос?")
    assert out.startswith("VOICE_ABORTED: paused by user")
    assert listed == []

    def no_speech(*a, **k):
        raise voice.NoSpeech()

    monkeypatch.setattr(server.voice_io, "listen", no_speech)
    monkeypatch.setattr(server.voice_io, "speak", lambda *a, **k: None)
    assert server.voice_listen().startswith("NO_SPEECH:")
    assert server.voice_ask("Вопрос?").startswith("NO_SPEECH:")

    def broken(*a, **k):
        raise voice.VoiceError("Hex is not installed")

    monkeypatch.setattr(server.voice_io, "listen", broken)
    assert server.voice_listen() == "error: Hex is not installed"
    monkeypatch.setattr(server.voice_io, "speak", broken)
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
    monkeypatch.setattr(server.voice_io, "status", lambda: {"model": "gigaam_v3"})
    monkeypatch.setattr(server, "_hud_visible", lambda: True)
    data = json.loads(server.voice_status())
    assert data["model"] == "gigaam_v3"
    assert data["control_paused"] is True
    assert data["access_closed"] is False
    assert data["microphone_muted"] is False
    assert data["hud_visible"] is True
    killswitch.MIC_STATE.set_muted(True)
    assert json.loads(server.voice_status())["microphone_muted"] is True
    status = json.loads(server.control_status())
    assert status["microphone_muted"] is True


def test_server_microphone_mute_is_separate_from_pause(server_env, monkeypatch):
    server, _ = server_env
    killswitch.MIC_STATE.set_muted(True)
    spoken = []
    monkeypatch.setattr(server.voice_io, "speak",
                        lambda text, **k: spoken.append(text))
    monkeypatch.setattr(voice, "_sd", lambda: pytest.fail("must not open audio"))
    assert server.voice_say("Привет") == "SPOKEN: Привет"
    assert spoken == ["Привет"]
    out = server.voice_listen()
    assert out.startswith("MIC_MUTED:")
    assert "Ctrl+Alt+M" in out
    out = server.voice_ask("Вопрос?")
    assert out.startswith("MIC_MUTED:")
    assert spoken == ["Привет"]  # voice_ask does not speak when the mic is muted
    killswitch.MIC_STATE.set_muted(False)


def test_mic_state_persists_toggles_and_fails_safe(tmp_path):
    path = tmp_path / "voice-mute.json"
    state = killswitch.MicState(path)
    assert state.is_muted() is False
    assert state.toggle() is True
    assert killswitch.MicState(path).is_muted() is True
    state.set_muted(False)
    assert killswitch.MicState(path).is_muted() is False
    path.write_text("{broken", encoding="utf-8")
    stamp = time.time() + 5
    os.utime(path, (stamp, stamp))
    assert killswitch.MicState(path).is_muted() is True


def test_overlay_mic_button_toggles_mic_state(voice_env):
    fake = types.SimpleNamespace(_mic_state=killswitch.MIC_STATE, _hud_dirty=False)
    overlay.ClaudeCursor._do_action(fake, "mic")
    assert fake._hud_dirty is True
    assert killswitch.MIC_STATE.is_muted() is True
    fake._hud_dirty = False
    overlay.ClaudeCursor._do_action(fake, "mic")
    assert killswitch.MIC_STATE.is_muted() is False
    assert fake._hud_dirty is True


def test_close_runtime_files_clears_voice_marker(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    for name in ("hud.json", "activity.json", "voice.json", "unrelated.txt",
                 "voice-mute.json"):
        (state_dir / name).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(killswitch, "STATE_DIR", state_dir)
    killswitch.clear_runtime_files()
    assert not (state_dir / "hud.json").exists()
    assert not (state_dir / "activity.json").exists()
    assert not (state_dir / "voice.json").exists()
    assert (state_dir / "unrelated.txt").exists()
    assert (state_dir / "voice-mute.json").exists()
