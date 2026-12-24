"""Filesystem locations for WinFrame runtime state.

All modules reference these attributes through the ``paths`` module (for
example ``paths.VOICE_INBOX_PATH``) so tests and tooling can redirect a single
location consistently.
"""
from __future__ import annotations

import os
from pathlib import Path

STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "winframe"

CONTROL_STATE_PATH = STATE_DIR / "control-state.json"
MIC_STATE_PATH = STATE_DIR / "voice-mute.json"
RATE_STATE_PATH = STATE_DIR / "voice-rate.json"
SPEECH_INTERRUPT_PATH = STATE_DIR / "voice-interrupt.json"
SPEECH_QUEUE_PATH = STATE_DIR / "voice-speech-queue.json"
TTS_CONFIG_PATH = STATE_DIR / "voice-tts.json"
TTS_DIR = STATE_DIR / "tts"

VOICE_STATE_PATH = STATE_DIR / "voice.json"
VOICE_LIVE_PATH = STATE_DIR / "voice-live.json"
VOICE_INBOX_PATH = STATE_DIR / "voice-inbox.json"
DAEMON_STATUS_PATH = STATE_DIR / "voice-daemon.json"
DAEMON_LOG_PATH = STATE_DIR / "voice-daemon.log"
VOICE_TMP_DIR = STATE_DIR / "voice-tmp"

HUD_PATH = STATE_DIR / "hud.json"
HUD_POS_PATH = STATE_DIR / "hud-pos.json"
ACTIVITY_PATH = STATE_DIR / "activity.json"
CURSOR_REQUEST_PATH = STATE_DIR / "cursor.json"
SESSIONS_DIR = STATE_DIR / "sessions"
