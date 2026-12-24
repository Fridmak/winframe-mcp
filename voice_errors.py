"""Public exception hierarchy for local voice I/O."""
from __future__ import annotations


class VoiceError(RuntimeError):
    """Voice I/O could not run because of configuration, hardware or engine failure."""


class VoiceAborted(VoiceError):
    """The user paused/closed access or hid the HUD while voice I/O was active."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class VoiceInterrupted(VoiceError):
    """Playback stopped because the user spoke or pressed stop."""

    def __init__(self, reason: str = "the user started speaking",
                 source: str = "barge_in") -> None:
        super().__init__(reason)
        self.reason = reason
        self.source = source


class NoSpeech(RuntimeError):
    """Listening finished without a non-empty transcript."""


class MicMuted(RuntimeError):
    """The user muted microphone input (HUD button or Ctrl+Alt+M)."""
