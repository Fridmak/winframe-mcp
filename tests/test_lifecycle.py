import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import control_state
import lifecycle
import paths


def test_session_registry_register_active_unregister_and_stale_cleanup(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(paths, "SESSIONS_DIR", sessions_dir)
    monkeypatch.setattr(lifecycle, "_process_create_time", lambda pid: 42.0)
    p1 = lifecycle.register_session(101)
    assert p1.exists()
    assert lifecycle.active_sessions() == [101]
    lifecycle.register_session(202)
    assert lifecycle.active_sessions() == [101, 202]
    assert lifecycle.unregister_session(101) is False
    assert lifecycle.active_sessions() == [202]
    assert lifecycle.unregister_session(202) is True
    assert lifecycle.active_sessions() == []
    lifecycle.register_session(303)
    monkeypatch.setattr(lifecycle, "_process_create_time", lambda pid: 99.0)
    assert lifecycle.active_sessions() == []
    assert not lifecycle._session_path(303).exists()


def test_close_control_latches_and_clears_runtime_markers(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    for name in ("hud.json", "activity.json", "voice.json", "voice-mute.json",
                 "voice-rate.json"):
        (state_dir / name).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(paths, "HUD_PATH", state_dir / "hud.json")
    monkeypatch.setattr(paths, "ACTIVITY_PATH", state_dir / "activity.json")
    monkeypatch.setattr(paths, "VOICE_STATE_PATH", state_dir / "voice.json")
    state = control_state.ControlState(state_dir / "control-state.json")
    monkeypatch.setattr(control_state, "STATE", state)
    lifecycle.close_control()
    assert state.is_closed() and state.is_paused()
    assert not (state_dir / "hud.json").exists()
    assert not (state_dir / "activity.json").exists()
    assert not (state_dir / "voice.json").exists()
    assert (state_dir / "voice-mute.json").exists()
    assert (state_dir / "voice-rate.json").exists()
