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
    monkeypatch.setattr(voice, "VOICE_INBOX_PATH", tmp_path / "voice-inbox.json")
    monkeypatch.setattr(voice, "DAEMON_STATUS_PATH", tmp_path / "voice-daemon.json")
    monkeypatch.setattr(voice, "TMP_DIR", tmp_path / "voice-tmp")
    monkeypatch.setattr(voice, "_AUDIO_MUTEX_NAME",
                        f"Local\\WinFrameVoiceTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice, "_INBOX_MUTEX_NAME",
                        f"Local\\WinFrameInboxTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice, "_DAEMON_MUTEX_NAME",
                        f"Local\\WinFrameDaemonTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice, "_DAEMON_LAUNCH_MUTEX_NAME",
                        f"Local\\WinFrameDaemonLaunchTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice, "ensure_daemon", lambda: True)
    monkeypatch.setattr(voice, "MUTED_FLUSH_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(voice, "_TENTATIVE_CAPTURES", [])
    monkeypatch.setattr(killswitch, "SPEECH_INTERRUPT_PATH",
                        tmp_path / "voice-interrupt.json")
    monkeypatch.setattr(killswitch, "STATE",
                        killswitch.ControlState(tmp_path / "control-state.json"))
    monkeypatch.setattr(killswitch, "MIC_STATE",
                        killswitch.MicState(tmp_path / "voice-mute.json"))
    monkeypatch.setattr(killswitch, "RATE_STATE",
                        killswitch.RateState(tmp_path / "voice-rate.json"))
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


def test_speak_uses_persisted_rate_unless_explicit(voice_env, monkeypatch):
    seen = []

    def fake_run_tts(text, voice_name, rate, stop_check=None):
        seen.append(rate)

    monkeypatch.setattr(voice, "_run_tts", fake_run_tts)
    killswitch.RATE_STATE.set(3)
    voice.speak("Привет")
    voice.speak("Привет", rate=-4)
    assert seen == [3, -4]


def test_rate_state_persists_clamps_and_falls_back(tmp_path):
    path = tmp_path / "voice-rate.json"
    state = killswitch.RateState(path)
    assert state.get() == 0
    assert state.adjust(1) == 1
    assert killswitch.RateState(path).get() == 1
    assert state.set(99) == 10
    assert state.adjust(5) == 10
    assert state.set(-99) == -10
    assert state.get() == -10
    path.write_text("{broken", encoding="utf-8")
    stamp = time.time() + 5
    os.utime(path, (stamp, stamp))
    assert killswitch.RateState(path).get() == 0


def test_speak_interrupted_by_user_clears_state(voice_env, monkeypatch):
    def fake_run_tts(text, voice_name, rate, stop_check=None):
        killswitch.request_speech_interrupt("barge_in")
        reason = stop_check()
        assert reason == voice._BARGE_IN_SENTINEL + ":barge_in"
        raise voice.VoiceAborted(reason)

    monkeypatch.setattr(voice, "_run_tts", fake_run_tts)
    with pytest.raises(voice.VoiceInterrupted, match="started speaking") as exc:
        voice.speak("Длинная фраза")
    assert exc.value.source == "barge_in"
    assert not voice.VOICE_STATE_PATH.exists()
    assert not killswitch.SPEECH_INTERRUPT_PATH.exists()


def test_manual_stop_interrupts_speech(voice_env, monkeypatch):
    def fake_run_tts(text, voice_name, rate, stop_check=None):
        killswitch.request_speech_interrupt()
        reason = stop_check()
        assert reason == voice._BARGE_IN_SENTINEL + ":manual"
        raise voice.VoiceAborted(reason)

    monkeypatch.setattr(voice, "_run_tts", fake_run_tts)
    with pytest.raises(voice.VoiceInterrupted, match="stopped by the user") as exc:
        voice.speak("Длинная фраза")
    assert exc.value.source == "manual"


def test_interrupt_request_must_be_fresh(voice_env):
    assert voice._interrupt_requested(time.time()) is None
    killswitch.request_speech_interrupt()
    assert voice._interrupt_requested(time.time() - 1) == "manual"
    assert voice._interrupt_requested(time.time() + 1) is None
    killswitch.request_speech_interrupt("barge_in")
    assert voice._interrupt_requested(time.time() - 1) == "barge_in"


# ------------------------------------------------------------------- listening
def test_record_wav_vad_writes_audio_and_releases_mic(voice_env, monkeypatch):
    fake = FakeSD(_blocks([(0.0, 3), (0.03, 6), (0.0, 20)]))
    monkeypatch.setattr(voice, "_sd", lambda: fake)
    path = voice_env / "clip.wav"
    voice._record_wav(path, 3, 0.4)
    assert fake.streams[0].closed
    with wave.open(str(path), "rb") as wav:
        assert wav.getframerate() == voice.SAMPLE_RATE
        assert 0.6 <= wav.getnframes() / wav.getframerate() < 2.0


def test_record_wav_no_speech_raises_and_releases_mic(voice_env, monkeypatch):
    fake = FakeSD([])
    monkeypatch.setattr(voice, "_sd", lambda: fake)
    path = voice_env / "clip.wav"
    with pytest.raises(voice.NoSpeech):
        voice._record_wav(path, 3, 0.4)
    assert fake.reads == int(3 / (voice.BLOCK_FRAMES / voice.SAMPLE_RATE))
    assert fake.streams[0].closed
    assert not path.exists()


def test_record_wav_abort_closes_stream(voice_env, monkeypatch):
    fake = FakeSD([])
    monkeypatch.setattr(voice, "_sd", lambda: fake)

    def stop():
        return "paused by user" if fake.reads >= 3 else None

    with pytest.raises(voice.VoiceAborted, match="paused by user"):
        voice._record_wav(voice_env / "clip.wav", 3, 0.4, stop_check=stop)
    assert fake.streams[0].closed


def test_muting_mid_recording_aborts_and_releases_mic(voice_env, monkeypatch):
    fake = FakeSD([])
    monkeypatch.setattr(voice, "_sd", lambda: fake)

    def stop():
        if fake.reads >= 3:
            killswitch.MIC_STATE.set_muted(True)
        return None

    with pytest.raises(voice.MicMuted):
        voice._record_wav(voice_env / "clip.wav", 3, 0.4, stop_check=stop)
    assert fake.streams[0].closed


def test_listen_returns_queued_message_without_opening_mic(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "_sd", lambda: pytest.fail("must not open audio"))
    voice._inbox_add("привет", 1.0)
    assert voice.listen(timeout_seconds=3) == "привет"
    assert voice.inbox() == []


def test_listen_validation(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "_sd", lambda: pytest.fail("must not open audio"))
    for kwargs in ({"timeout_seconds": 2}, {"timeout_seconds": 121},
                   {"timeout_seconds": float("nan")}):
        with pytest.raises(voice.VoiceError):
            voice.listen(**kwargs)
    for bad in (-1, 121, float("nan")):
        with pytest.raises(voice.VoiceError):
            voice.inbox(timeout_seconds=bad)


def test_listen_refuses_when_microphone_muted_without_queue(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "MUTED_FLUSH_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(voice, "_sd", lambda: pytest.fail("must not open audio"))
    killswitch.MIC_STATE.set_muted(True)
    with pytest.raises(voice.MicMuted):
        voice.listen(timeout_seconds=3)


def test_listen_returns_pre_mute_queue_even_while_muted(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "_sd", lambda: pytest.fail("must not open audio"))
    voice._inbox_add("сказано до выключения", 0.5)
    killswitch.MIC_STATE.set_muted(True)
    assert voice.listen(timeout_seconds=3) == "сказано до выключения"
    # queued messages remain readable through voice_inbox while muted
    voice._inbox_add("ещё одно", 0.5)
    assert [m["text"] for m in voice.inbox()] == ["ещё одно"]


def test_record_wav_flushes_captured_speech_when_muted(voice_env, monkeypatch):
    fake = FakeSD(_blocks([(0.0, 3), (0.03, 8)]))
    monkeypatch.setattr(voice, "_sd", lambda: fake)

    def stop():
        if fake.reads >= 6:
            killswitch.MIC_STATE.set_muted(True)
        return None

    path = voice_env / "before-mute.wav"
    voice._record_wav(path, 3, 0.4, stop_check=stop, flush_on_mute=True)
    assert fake.streams[0].closed
    with wave.open(str(path), "rb") as wav:
        assert wav.getnframes() / wav.getframerate() > 0.3


def test_inbox_waits_briefly_for_pre_mute_capture(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "MUTED_FLUSH_GRACE_SECONDS", 0.05)
    killswitch.MIC_STATE.set_muted(True)
    started = time.monotonic()
    assert voice.inbox(timeout_seconds=0) == []
    assert time.monotonic() - started >= 0.04


def test_listen_aborts_on_stop_before_queue(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "_sd", lambda: pytest.fail("must not open audio"))
    voice._inbox_add("late", 0.1)
    with pytest.raises(voice.VoiceAborted, match="paused by user"):
        voice.listen(timeout_seconds=3, stop_check=lambda: "paused by user")
    assert len(voice.inbox()) == 1


def test_wait_for_message_filters_old_and_times_out(voice_env):
    voice._inbox_add("old", 0.1)
    with voice._inbox_lock():
        messages = voice._inbox_read_unlocked()
        messages[0]["created_at"] = time.time() - 100
        voice._inbox_write_unlocked(messages)
    assert voice._wait_for_message(0.05, min_created_at=time.time() - 10) is None
    found = voice._wait_for_message(0.05, min_created_at=time.time() - 200)
    assert found["text"] == "old" and found["created_at"] > 0
    assert voice.inbox() == []


def test_inbox_collects_trims_consumes_and_peeks(voice_env):
    for index in range(25):
        voice._inbox_add(f"m{index}", 0.1)
    peeked = voice.inbox(consume=False)
    assert len(peeked) == voice.MAX_INBOX_MESSAGES
    assert peeked[0]["text"] == "m5" and peeked[-1]["text"] == "m24"
    consumed = voice.inbox(consume=True)
    assert [m["text"] for m in consumed] == [m["text"] for m in peeked]
    assert voice.inbox() == []
    assert voice.inbox_count() == 0


def test_daemon_status_roundtrip(voice_env):
    voice._write_daemon_status()
    status = voice._read_daemon_status()
    assert status["pid"] == os.getpid()
    assert status["code_mtime"] == voice._code_mtime()
    voice._clear_daemon_status()
    assert voice._read_daemon_status() is None


def test_daemon_control_and_capture_reasons(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "_hud_visible", lambda: True)
    assert voice._daemon_control_reason() is None
    killswitch.STATE.set_paused(True)
    assert voice._daemon_control_reason() == "paused by the user"
    killswitch.STATE.close_access()
    assert voice._daemon_control_reason() == "access closed by the user"
    killswitch.STATE.reopen()
    killswitch.MIC_STATE.set_muted(True)
    assert voice._daemon_control_reason() == "microphone muted by the user"
    killswitch.MIC_STATE.set_muted(False)
    monkeypatch.setattr(voice, "_hud_visible", lambda: False)
    assert voice._daemon_control_reason() == "the HUD is not visible"
    monkeypatch.setattr(voice, "_hud_visible", lambda: True)
    with voice.audio_lock():
        assert voice._daemon_capture_stop_reason() == "assistant is speaking"


def test_daemon_transcribe_job_queues_and_deletes_wav(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "_daemon_gate_reason", lambda: None)
    monkeypatch.setattr(voice, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice, "resolve_language", lambda: "ru")
    seen = {}

    def fake_transcribe(path, model, language, stop_check=None):
        seen.update(path=path, model=model, language=language)
        return "нарисуй цветок"

    monkeypatch.setattr(voice, "_transcribe", fake_transcribe)
    path = voice_env / "utterance.wav"
    path.write_bytes(b"RIFF")
    assert voice._DAEMON_TRANSCRIBE_SLOTS.acquire(blocking=False)
    voice._daemon_transcribe_job(path, time.time() - 1.0)
    messages = voice.inbox()
    assert [m["text"] for m in messages] == ["нарисуй цветок"]
    assert seen["model"] == "gigaam_v3" and seen["language"] == "ru"
    assert not path.exists()


def test_daemon_transcribe_job_queues_capture_muted_after_speech(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "_daemon_gate_reason", lambda: None)
    monkeypatch.setattr(voice, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice, "resolve_language", lambda: "ru")
    monkeypatch.setattr(voice, "_transcribe", lambda *a, **k: "сказал до выключения")
    killswitch.MIC_STATE.set_muted(True)
    path = voice_env / "utterance.wav"
    path.write_bytes(b"RIFF")
    assert voice._DAEMON_TRANSCRIBE_SLOTS.acquire(blocking=False)
    voice._daemon_transcribe_job(path, time.time())
    assert [m["text"] for m in voice.inbox()] == ["сказал до выключения"]
    assert not path.exists()


def test_daemon_transcribe_job_discards_on_pause(voice_env, monkeypatch):
    monkeypatch.setattr(voice, "_daemon_gate_reason", lambda: "paused by the user")
    monkeypatch.setattr(voice, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice, "resolve_language", lambda: "ru")
    monkeypatch.setattr(voice, "_transcribe", lambda *a, **k: pytest.fail("must not transcribe"))
    path = voice_env / "utterance.wav"
    path.write_bytes(b"RIFF")
    assert voice._DAEMON_TRANSCRIBE_SLOTS.acquire(blocking=False)
    voice._daemon_transcribe_job(path, time.time())
    assert voice.inbox() == []
    assert not path.exists()


def test_daemon_barge_in_interrupts_after_two_seconds_and_queues(voice_env, monkeypatch):
    class InlineThread:
        def __init__(self, target, args=(), kwargs=None, **kwargs_extra):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    fake = FakeSD(_blocks([(0.0, 3), (0.03, 50), (0.0, 30)]))
    monkeypatch.setattr(voice, "_sd", lambda: fake)
    monkeypatch.setattr(voice, "_daemon_control_reason", lambda: None)
    monkeypatch.setattr(voice, "_daemon_gate_reason", lambda: None)
    monkeypatch.setattr(voice, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice, "resolve_language", lambda: "ru")
    monkeypatch.setattr(voice, "_transcribe", lambda *a, **k: "подожди, я не договорил")
    monkeypatch.setattr(voice, "audio_lock_busy", lambda: True)
    monkeypatch.setattr(voice.threading, "Thread", InlineThread)
    voice._daemon_barge_in_monitor()
    assert killswitch.SPEECH_INTERRUPT_PATH.exists()
    assert [m["text"] for m in voice.inbox()] == ["подожди, я не договорил"]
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
                    killswitch.MIC_STATE.set_muted(True)
                return result

            stream.read = read
            return stream

    fake = MuteAtSD(_blocks([(0.0, 3), (0.03, 12), (0.0, 30),
                             (0.03, 12), (0.0, 40)]))
    monkeypatch.setattr(voice, "_sd", lambda: fake)
    monkeypatch.setattr(voice, "_daemon_control_reason",
                        lambda: "microphone muted by the user"
                        if killswitch.MIC_STATE.is_muted() else None)
    monkeypatch.setattr(voice, "_daemon_gate_reason", lambda: None)
    monkeypatch.setattr(voice, "resolve_model", lambda: "gigaam_v3")
    monkeypatch.setattr(voice, "resolve_language", lambda: "ru")
    monkeypatch.setattr(voice, "_transcribe", lambda *a, **k: "короткая фраза")
    monkeypatch.setattr(voice, "audio_lock_busy", lambda: True)
    monkeypatch.setattr(voice.threading, "Thread", InlineThread)
    voice._daemon_barge_in_monitor()
    assert fake.streams[0].closed
    assert not killswitch.SPEECH_INTERRUPT_PATH.exists()
    messages = voice.inbox(timeout_seconds=0)
    assert [m["text"] for m in messages] == ["короткая фраза", "короткая фраза"]


def test_daemon_barge_in_ignores_short_sounds(voice_env, monkeypatch):
    fake = FakeSD(_blocks([(0.0, 3), (0.03, 20), (0.0, 40)]))
    monkeypatch.setattr(voice, "_sd", lambda: fake)
    monkeypatch.setattr(voice, "_daemon_control_reason", lambda: None)
    monkeypatch.setattr(voice, "audio_lock_busy", lambda: fake.reads < 25)
    monkeypatch.setattr(voice, "_transcribe", lambda *a, **k: pytest.fail("must not transcribe"))
    voice._daemon_barge_in_monitor()
    assert not killswitch.SPEECH_INTERRUPT_PATH.exists()
    assert voice.inbox() == []
    assert fake.streams[0].closed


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
    monkeypatch.setattr(voice, "daemon_running", lambda: True)
    monkeypatch.setattr(voice, "inbox_count", lambda: 2)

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
    assert data["model"] and data["language"]
    assert data["input_error"] is None and data["output_error"] is None
    killswitch.MIC_STATE.set_muted(True)
    assert voice.status()["microphone_muted"] is True
    killswitch.RATE_STATE.set(4)
    assert voice.status()["tts_rate"] == 4


# -------------------------------------------------------------------- HUD line
def test_voice_hud_line_modes_and_staleness():
    now = time.time()
    assert overlay._voice_hud_line(None, now, False) == ""
    assert overlay._voice_hud_line({"mode": "ambient", "updated_at": now}, now, False) == "Слушаю…"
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
    assert [b[4] for b in base_buttons] == ["pause", "close", "mic", "interrupt",
                                           "slower", "faster"]
    _, _, voice_h = overlay._render_hud_image("AI", "Блокнот", [], 0, 0, False, None, None,
                                              "Слушаю ответ…")
    assert voice_h == base_h + 16
    _, _, paused_h = overlay._render_hud_image("AI", "Блокнот", [], 0, 0, True, None, None,
                                               "Слушаю ответ…")
    assert paused_h == base_h
    _, muted_buttons, muted_h = overlay._render_hud_image(
        "AI", "Блокнот", [], 0, 0, False, None, None, "", True)
    assert [b[4] for b in muted_buttons] == ["pause", "close", "mic", "interrupt",
                                             "slower", "faster"]
    assert muted_h == base_h
    _, _, faster_h = overlay._render_hud_image(
        "AI", "Блокнот", [], 0, 0, False, None, None, "", False, 3)
    assert faster_h == base_h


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
    monkeypatch.setattr(voice, "VOICE_INBOX_PATH", tmp_path / "voice-inbox.json")
    monkeypatch.setattr(voice, "DAEMON_STATUS_PATH", tmp_path / "voice-daemon.json")
    monkeypatch.setattr(voice, "TMP_DIR", tmp_path / "voice-tmp")
    monkeypatch.setattr(voice, "_AUDIO_MUTEX_NAME",
                        f"Local\\WinFrameVoiceToolTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice, "_INBOX_MUTEX_NAME",
                        f"Local\\WinFrameInboxToolTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice, "_DAEMON_MUTEX_NAME",
                        f"Local\\WinFrameDaemonToolTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice, "_DAEMON_LAUNCH_MUTEX_NAME",
                        f"Local\\WinFrameDaemonLaunchToolTest-{os.getpid()}-{tmp_path.name}")
    monkeypatch.setattr(voice, "ensure_daemon", lambda: True)
    monkeypatch.setattr(voice, "MUTED_FLUSH_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(voice, "_TENTATIVE_CAPTURES", [])
    monkeypatch.setattr(killswitch, "SPEECH_INTERRUPT_PATH",
                        tmp_path / "voice-interrupt.json")
    monkeypatch.setattr(killswitch, "STATE_DIR", tmp_path / "state")
    (tmp_path / "state").mkdir(exist_ok=True)
    monkeypatch.setattr(killswitch, "MIC_STATE",
                        killswitch.MicState(tmp_path / "voice-mute.json"))
    monkeypatch.setattr(killswitch, "RATE_STATE",
                        killswitch.RateState(tmp_path / "voice-rate.json"))
    return server, state


def test_server_release_control_hides_and_latches(server_env):
    server, state = server_env
    (killswitch.STATE_DIR / "hud.json").write_text("{}", encoding="utf-8")
    (killswitch.STATE_DIR / "voice.json").write_text("{}", encoding="utf-8")
    out = server.release_control()
    assert out.startswith("CONTROL_CLOSED:")
    assert state.is_closed() and state.is_paused()
    assert not (killswitch.STATE_DIR / "hud.json").exists()
    assert not (killswitch.STATE_DIR / "voice.json").exists()
    assert server.release_control().startswith("CONTROL_CLOSED:")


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
    listen_calls = []

    def fake_speak(text, voice=None, rate=0, stop_check=None):
        calls["say"] = (text, voice, rate)
        assert stop_check() is None

    def fake_listen_message(timeout_seconds=20.0, stop_check=None, min_created_at=None):
        listen_calls.append((timeout_seconds, min_created_at))
        assert stop_check() is None
        return {"text": "да, нарисуй", "created_at": time.time(), "duration": 1.0}

    monkeypatch.setattr(server.voice_io, "speak", fake_speak)
    monkeypatch.setattr(server.voice_io, "listen_message", fake_listen_message)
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


def test_server_voice_listen_fresh_only_vs_include_queued(server_env, monkeypatch):
    server, _ = server_env
    now = time.time()
    seen = []

    def fake_listen_message(timeout_seconds=20.0, stop_check=None, min_created_at=None):
        seen.append(min_created_at)
        if min_created_at is None:
            return {"text": "старое", "created_at": now - 30.0, "duration": 1.0}
        return {"text": "новое", "created_at": now, "duration": 0.5}

    monkeypatch.setattr(server.voice_io, "listen_message", fake_listen_message)
    fresh = server.voice_listen(5)
    assert fresh.startswith("USER_SAID: новое\nTIMING: age_seconds=")
    assert seen[0] is not None
    queued = server.voice_listen(5, include_queued=True)
    assert queued.startswith("USER_SAID: старое\nTIMING: age_seconds=")
    assert seen[1] is None
    age_text = queued.split("age_seconds=", 1)[1].split(",", 1)[0]
    assert float(age_text) >= 29.0


def test_server_voice_say_default_rate_is_user_setting(server_env, monkeypatch):
    server, _ = server_env
    seen = []

    def fake_speak(text, voice=None, rate=None, stop_check=None):
        seen.append((text, rate))
        assert stop_check() is None

    monkeypatch.setattr(server.voice_io, "speak", fake_speak)
    assert server.voice_say("Привет") == "SPOKEN: Привет"
    assert seen == [("Привет", None)]


def test_server_voice_inbox_tool(server_env, monkeypatch):
    server, _ = server_env
    now = time.time()
    captured = {}

    def fake_inbox(timeout_seconds=0.0, consume=True, stop_check=None):
        captured.update(timeout_seconds=timeout_seconds, consume=consume)
        assert stop_check() is None
        return [{"text": "первое", "created_at": now - 2.5, "duration": 1.0},
                {"text": "второе", "created_at": now, "duration": 0.5}]

    monkeypatch.setattr(server.voice_io, "inbox", fake_inbox)
    data = json.loads(server.voice_inbox(timeout_seconds=0, consume=False))
    assert [m["text"] for m in data["messages"]] == ["первое", "второе"]
    assert data["messages"][0]["age_seconds"] >= 2.4
    assert data["messages"][0]["said_at"] != "unknown"
    assert data["messages"][1]["said_at"] != "unknown"
    assert data["microphone_muted"] is False
    assert captured == {"timeout_seconds": 0.0, "consume": False}
    killswitch.MIC_STATE.set_muted(True)
    assert json.loads(server.voice_inbox())["microphone_muted"] is True


def test_server_voice_ask_returns_interrupting_speech(server_env, monkeypatch):
    server, _ = server_env

    def interrupted(*a, **k):
        raise voice.VoiceInterrupted()

    calls = []

    def fake_listen_message(timeout_seconds=20.0, stop_check=None, min_created_at=None):
        calls.append((timeout_seconds, min_created_at))
        return {"text": "подожди, я не то спросил", "created_at": time.time(),
                "duration": 1.0}

    monkeypatch.setattr(server.voice_io, "speak", interrupted)
    monkeypatch.setattr(server.voice_io, "listen_message", fake_listen_message)
    out = server.voice_ask("Вопрос?", timeout_seconds=10)
    assert out.startswith("USER_SAID: подожди, я не то спросил\nTIMING: age_seconds=")
    assert calls and calls[0][0] == 10.0 and calls[0][1] is not None


def test_server_voice_say_reports_interruption(server_env, monkeypatch):
    server, _ = server_env

    def interrupted(*a, **k):
        raise voice.VoiceInterrupted()

    monkeypatch.setattr(server.voice_io, "speak", interrupted)
    out = server.voice_say("Длинная фраза")
    assert out.startswith("VOICE_INTERRUPTED:")
    assert "voice_inbox" in out


def test_server_voice_ask_manual_stop_does_not_wait(server_env, monkeypatch):
    server, _ = server_env

    def interrupted(*a, **k):
        raise voice.VoiceInterrupted("speech was stopped by the user", source="manual")

    listened = []
    monkeypatch.setattr(server.voice_io, "speak", interrupted)
    monkeypatch.setattr(server.voice_io, "listen_message",
                        lambda *a, **k: listened.append(1) or {"text": "x", "created_at": time.time()})
    out = server.voice_ask("Вопрос?")
    assert out.startswith("VOICE_INTERRUPTED:")
    assert listened == []


def test_server_voice_tool_outcomes(server_env, monkeypatch):
    server, _ = server_env

    def abort(*a, **k):
        raise voice.VoiceAborted("paused by user")

    monkeypatch.setattr(server.voice_io, "speak", abort)
    out = server.voice_say("Привет")
    assert out.startswith("VOICE_ABORTED: paused by user")
    assert "Stop and wait" in out
    listed = []
    monkeypatch.setattr(server.voice_io, "listen_message",
                        lambda *a, **k: listed.append(1) or {"text": "no", "created_at": time.time()})
    out = server.voice_ask("Вопрос?")
    assert out.startswith("VOICE_ABORTED: paused by user")
    assert listed == []

    def no_speech(*a, **k):
        raise voice.NoSpeech()

    monkeypatch.setattr(server.voice_io, "listen_message", no_speech)
    monkeypatch.setattr(server.voice_io, "speak", lambda *a, **k: None)
    assert server.voice_listen().startswith("NO_SPEECH:")
    assert server.voice_ask("Вопрос?").startswith("NO_SPEECH:")

    def broken(*a, **k):
        raise voice.VoiceError("Hex is not installed")

    monkeypatch.setattr(server.voice_io, "listen_message", broken)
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
    assert data["tts_rate"] == 0
    assert data["hud_visible"] is True
    killswitch.MIC_STATE.set_muted(True)
    killswitch.RATE_STATE.set(3)
    info = json.loads(server.voice_status())
    assert info["microphone_muted"] is True
    assert info["tts_rate"] == 3
    status = json.loads(server.control_status())
    assert status["microphone_muted"] is True
    assert status["tts_rate"] == 3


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


def test_overlay_speed_buttons_adjust_persisted_rate(voice_env):
    fake = types.SimpleNamespace(_rate_state=killswitch.RATE_STATE, _hud_dirty=False)
    overlay.ClaudeCursor._do_action(fake, "faster")
    assert fake._hud_dirty is True and killswitch.RATE_STATE.get() == 1
    overlay.ClaudeCursor._do_action(fake, "slower")
    overlay.ClaudeCursor._do_action(fake, "slower")
    assert killswitch.RATE_STATE.get() == -1


def test_overlay_interrupt_button_requests_speech_stop(voice_env):
    fake = types.SimpleNamespace(_hud_dirty=False)
    overlay.ClaudeCursor._do_action(fake, "interrupt")
    assert fake._hud_dirty is True
    assert killswitch.SPEECH_INTERRUPT_PATH.exists()
    data = json.loads(killswitch.SPEECH_INTERRUPT_PATH.read_text(encoding="utf-8"))
    assert data["at"] > 0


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
