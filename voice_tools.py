"""MCP tool definitions for WinFrame local voice interaction."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import time
from typing import Callable

import control_state
import voice
import voice_errors
import voice_speech
import voice_store
import voice_tts

TURN_RECENT_SECONDS = 20.0
TURN_DEFAULT_TIMEOUT_SECONDS = 15.0
TURN_ECHO_COOLDOWN_SECONDS = 0.25


@dataclass(frozen=True)
class VoiceToolContext:
    """Server callbacks needed by the voice tools (gate, audit, HUD check)."""

    stop_reason: Callable[[], str | None]
    audit: Callable[..., None]
    hud_visible: Callable[[], bool]


def _voice_timing(created_at) -> tuple[float, str]:
    """Return (age_seconds, local ISO timestamp) for a message created time."""
    try:
        created = float(created_at or 0)
    except (TypeError, ValueError):
        created = 0.0
    age = max(0.0, time.time() - created) if created > 0 else 0.0
    try:
        said_at = (datetime.fromtimestamp(created).astimezone().isoformat(timespec="seconds")
                   if created > 0 else "unknown")
    except (OSError, OverflowError, ValueError):
        said_at = "unknown"
    return age, said_at


def _format_voice_message(message: dict, action: str, audit) -> str:
    text = str(message.get("text") or "")
    age, said_at = _voice_timing(message.get("created_at"))
    audit("VOICE_LISTEN", action=action, chars=len(text),
          age_seconds=round(age, 1), said_at=said_at)
    return (f"USER_SAID: {text}\n"
            f"TIMING: age_seconds={age:.1f}, said_at={said_at}")


def _merge_recent_messages(messages: list[dict]) -> dict:
    """Join consecutive unconsumed utterances into one turn message."""
    if len(messages) == 1:
        return messages[0]
    texts = [str(item.get("text") or "").strip() for item in messages]
    created_values = []
    duration = 0.0
    for item in messages:
        try:
            created_values.append(float(item.get("created_at") or 0))
        except (TypeError, ValueError):
            pass
        try:
            duration += float(item.get("duration") or 0)
        except (TypeError, ValueError):
            pass
    return {
        "text": " ".join(text for text in texts if text),
        "created_at": max(created_values) if created_values else 0.0,
        "duration": duration,
    }


def register_voice_tools(mcp, guard, ctx: VoiceToolContext) -> dict[str, Callable]:
    """Define and register voice_say/listen/inbox/ask/status; return the callables."""
    audit = ctx.audit

    def voice_call(action: str, fn: Callable[[], str]) -> str:
        try:
            return fn()
        except voice_errors.VoiceInterrupted:
            audit("VOICE_INTERRUPTED", action=action)
            return ("VOICE_INTERRUPTED: the user started speaking, so playback stopped. "
                    "Call voice_turn, voice_inbox or voice_listen to read what the user "
                    "said, then respond to it.")
        except voice_errors.MicMuted:
            audit("VOICE_MIC_MUTED", action=action)
            return ("MIC_MUTED: the user muted microphone input (HUD microphone button or "
                    "Ctrl+Alt+M). Do not listen or ask spoken questions; continue without "
                    "listening, use voice_say if speech is still appropriate, or wait for "
                    "the user to unmute.")
        except voice_errors.VoiceAborted as exc:
            audit("VOICE_ABORTED", action=action, reason=exc.reason)
            return (f"VOICE_ABORTED: {exc.reason}. Audio stopped and microphone released. "
                    "Stop and wait for the user.")
        except voice_errors.NoSpeech:
            audit("VOICE_NO_SPEECH", action=action)
            return ("NO_SPEECH: no speech was detected before the timeout. "
                    "Ask the user again or continue without voice.")
        except voice_errors.VoiceError as exc:
            audit("VOICE_ERROR", action=action, error=str(exc)[:240])
            return f"error: {exc}"

    def say_impl(text: str, voice_name: str = "", rate: int | None = None,
                 wait: bool = True) -> str:
        normalized = (text or "").strip()
        effective_rate = control_state.RATE_STATE.get() if rate is None else rate
        if not wait:
            item = voice_speech.enqueue(normalized, voice=voice_name or None,
                                        rate=rate)
            audit("VOICE_SAY_QUEUED", chars=len(item["text"]),
                  rate=effective_rate, pending=voice_speech.queue_count())
            return f"QUEUED: {item['text'][:160]}"
        voice_tts.speak(normalized, voice=voice_name or None, rate=rate,
                        stop_check=ctx.stop_reason)
        audit("VOICE_SAY", chars=len(normalized), rate=effective_rate)
        return f"SPOKEN: {normalized[:160]}"

    def live_payload() -> dict | None:
        live = voice_store.read_live()
        if not live:
            return None
        age, said_at = _voice_timing(live.get("updated_at"))
        return {
            "text": live.get("text", ""),
            "age_seconds": round(age, 1),
            "said_at": said_at,
        }

    def listen_impl(timeout_seconds: float = 20.0,
                    min_created_at: float | None = None,
                    action: str = "listen") -> str:
        message = voice.listen_message(
            timeout_seconds=timeout_seconds, stop_check=ctx.stop_reason,
            min_created_at=min_created_at,
        )
        return _format_voice_message(message, action, audit)

    def pop_recent_turn_messages() -> list[dict]:
        """Consume unprocessed dialogue speech from the recent turn window."""
        cutoff = time.time() - TURN_RECENT_SECONDS
        return voice_store.inbox_pop(consume=True, all_messages=True,
                                     min_created_at=cutoff)

    def finish_turn_speech(started_at: float, timeout_seconds: float) -> str:
        """Wait for fresh speech and return it, or raise the usual voice errors."""
        stop = ctx.stop_reason()
        if stop:
            raise voice_errors.VoiceAborted(stop)
        time.sleep(TURN_ECHO_COOLDOWN_SECONDS)
        stop = ctx.stop_reason()
        if stop:
            raise voice_errors.VoiceAborted(stop)
        return listen_impl(timeout_seconds, min_created_at=started_at,
                           action="turn")

    def turn_impl(say_text: str = "",
                  timeout_seconds: float = TURN_DEFAULT_TIMEOUT_SECONDS,
                  voice_name: str = "", rate: int | None = None) -> str:
        timeout = voice.validate_listen_timeout(timeout_seconds)
        normalized = (say_text or "").strip()
        recent = pop_recent_turn_messages()
        if recent:
            audit("VOICE_TURN", source="recent_queue", parts=len(recent),
                  timeout_seconds=timeout, speak_skipped=bool(normalized))
            return _format_voice_message(_merge_recent_messages(recent),
                                         "turn", audit)
        if control_state.MIC_STATE.is_muted():
            raise voice_errors.MicMuted()
        started_at = time.time()
        if voice_store.read_live() is not None:
            audit("VOICE_TURN", source="live_partial",
                  timeout_seconds=timeout, speak_skipped=bool(normalized))
            return listen_impl(timeout, min_created_at=started_at,
                               action="turn")
        if normalized:
            try:
                say_impl(normalized, voice_name, rate)
            except voice_errors.VoiceInterrupted as exc:
                audit("VOICE_INTERRUPTED", action="turn", source=exc.source)
                if exc.source != "barge_in":
                    raise
                return listen_impl(timeout, min_created_at=started_at,
                                   action="turn")
            return finish_turn_speech(started_at, timeout)
        audit("VOICE_TURN", source="listen_only",
              timeout_seconds=timeout)
        return listen_impl(timeout, min_created_at=started_at,
                           action="turn")

    @mcp.tool()
    @guard
    def voice_say(text: str, voice: str = "", rate: int | None = None,
                  wait: bool = True) -> str:
        """Speak text through the local Windows SAPI voice; optionally enqueue it.

        text: plain text to speak, 1-1500 characters. voice: optional voice override
        for the active TTS backend — a case-insensitive SAPI voice description
        fragment for SAPI, or an installed voice name (baya, xenia, dmitri...) for
        Piper/Silero. Omit it to use the configured default; use voice_set_voice to
        change the default backend/voice, and voice_status to list installed ones.
        rate: optional integer -10..10 (0 normal; negative slower,
        positive faster); omit to use the user's persisted HUD speech-rate setting
        (default 0, shown in voice_status.tts_rate).
        wait=True (default) blocks until playback finishes and returns
        "SPOKEN: <preview>". wait=False validates and enqueues the text for ordered
        background playback, returning "QUEUED: <preview>" immediately so the agent
        can keep calling desktop/browser tools and enqueue more chunks while speech
        plays; queued items play sequentially, are reported by
        voice_status.speech_queue_pending, and are cleared on barge-in, manual stop,
        pause/close or HUD loss.
        Also returns "VOICE_INTERRUPTED: ..." when blocking playback stops because
        the user started speaking for ~2 s or pressed the stop button/hotkey (call
        voice_turn/voice_inbox/voice_listen to read the interrupting speech),
        "VOICE_ABORTED: ..." if the user pauses/closes access or hides the HUD
        during playback, or "error: ...". Audio stays local and does not change
        focus or clipboard. Works even while microphone input is muted. Prefer
        voice_turn for spoken dialogue and questions; use voice_say(wait=False)
        for streaming narration while continuing other tool work."""
        return voice_call("say", lambda: say_impl(text, voice, rate, wait))

    @mcp.tool()
    @guard
    def voice_listen(timeout_seconds: float = 20.0, include_queued: bool = False) -> str:
        """Wait for and consume a NEW utterance captured by the background listener.

        timeout_seconds: total wait for fresh speech, 3..120 (default 20). By default
        only speech captured after this call is returned; older queued messages stay
        in the inbox for voice_inbox, so stale words are not mistaken for a reply.
        include_queued=True instead returns the oldest queued message immediately
        when one exists. While control is active, the HUD is visible and the
        microphone is enabled, the background listener continuously transcribes
        speech with the local Hex app and queues it; natural pauses up to about
        1.6 s keep one utterance together, and in-progress text is available as
        voice_inbox `live` while you or the tool is busy. Speech captured just
        before a microphone mute is still delivered.
        Returns "USER_SAID: <transcript>\\nTIMING: age_seconds=..., said_at=...",
        "NO_SPEECH: ..." on timeout, "VOICE_ABORTED: ..." if paused/closed/HUD
        hidden, "MIC_MUTED: ..." when muted with nothing queued/captured, or
        "error: ...". Check age_seconds before treating speech as a fresh reply.
        In live dialogue prefer voice_turn, which also returns recent unconsumed
        speech before speaking."""
        since = None if include_queued else time.time()
        return voice_call("listen", lambda: listen_impl(timeout_seconds, since))

    @mcp.tool()
    @guard
    def voice_inbox(timeout_seconds: float = 0.0, consume: bool = True) -> str:
        """Return speech the user said earlier that was queued by the background listener.

        Call this at the start of a voice turn, between long task steps, and before
        ending your reply: the background listener captures and transcribes speech
        even while you are busy or another tool is running. In live voice dialogue
        prefer voice_turn, which automatically consumes recent unconsumed speech
        before speaking; use voice_inbox to peek, to drain older entries, or
        between steps of a long desktop task. timeout_seconds (0..120, default 0)
        optionally waits for at least one message. consume=True (default) removes
        returned messages from the shared inbox; consume=False peeks.
        Returns JSON {"messages": [{"text": ..., "age_seconds": ..., "said_at": ...}],
        "live": {"text": ..., "age_seconds": ..., "said_at": ...} or null,
        "microphone_muted": bool}; an empty list means no finished utterance yet;
        `live` is the fresh partial transcript while the user is still speaking
        (non-blocking, does not consume anything). age_seconds tells how long ago
        the user spoke (large values are old queued speech, not an immediate
        reply). Works with already queued messages even while the microphone is
        muted. Returns "VOICE_ABORTED: ..." if paused/closed/HUD hidden during a
        wait, or "error: ..."."""
        def run() -> str:
            messages = voice.inbox(timeout_seconds=timeout_seconds, consume=consume,
                                   stop_check=ctx.stop_reason)
            queued = []
            for message in messages:
                age, said_at = _voice_timing(message.get("created_at"))
                queued.append({
                    "text": message.get("text", ""),
                    "age_seconds": round(age, 1),
                    "said_at": said_at,
                })
            live = live_payload()
            audit("VOICE_INBOX", count=len(queued), consume=bool(consume),
                  live=bool(live))
            return json.dumps({"messages": queued, "live": live,
                               "microphone_muted": control_state.MIC_STATE.is_muted()},
                              ensure_ascii=False)

        return voice_call("inbox", run)

    @mcp.tool()
    @guard
    def voice_turn(say: str = "",
                   timeout_seconds: float = TURN_DEFAULT_TIMEOUT_SECONDS,
                   voice: str = "", rate: int | None = None) -> str:
        """Run one live voice-dialogue turn: answer pending speech or speak and listen.

        Preferred tool for interactive voice dialogue: one call per turn, with
        minimal idle waiting. Before speaking it returns any unconsumed user
        speech from the last 20 s (merged into one transcript) or waits for the
        current in-progress utterance, WITHOUT speaking `say`; this lets you
        answer an interruption heard while you were thinking instead of talking
        over the user. Otherwise it speaks `say` through Windows SAPI when
        non-empty and waits for the user's next utterance, returning as soon as
        the utterance completes; speech captured during TTS and barge-in
        interruptions count as fresh. Empty `say` just listens.
        say: optional line to speak, 0-1500 characters. timeout_seconds: wait for
        the user's reply, 3..120 (default 15); use 8-15 in live dialogue and avoid
        30 s waits. voice/rate are passed to SAPI when speaking (rate None uses
        the user's persisted HUD speech-rate setting).
        Returns "USER_SAID: <transcript>\\nTIMING: age_seconds=..., said_at=...",
        "NO_SPEECH: ..." if the user stays silent for the timeout, "MIC_MUTED: ..."
        when muted with no recent speech, "VOICE_ABORTED: ..." if paused/closed/HUD
        hidden, "VOICE_INTERRUPTED: ..." if stopped manually/from the HUD, or
        "error: ...". Local audio only; temporary WAVs are deleted."""
        return voice_call("turn",
                          lambda: turn_impl(say, timeout_seconds, voice, rate))

    @mcp.tool()
    @guard
    def voice_ask(text: str, timeout_seconds: float = 20.0,
                  voice: str = "", rate: int | None = None) -> str:
        """Speak a question aloud, then wait for the user's fresh spoken reply.

        Older convenience wrapper around voice_say + a short echo cooldown +
        voice_listen; prefer voice_turn for live dialogue (it also handles recent
        queued speech and live partials before speaking).
        text: brief question (1-1500 chars), one question at a time. voice/rate are
        passed to SAPI (rate None uses the user's persisted HUD speech-rate setting);
        timeout_seconds (3..120, default 20) bounds waiting for the reply after the
        question finishes. Older already-queued messages are ignored (read them
        separately with voice_inbox).
        Returns the same outcomes as voice_listen ("USER_SAID: ...\\nTIMING: ...",
        "NO_SPEECH: ...", "VOICE_ABORTED: ...", "MIC_MUTED: ...", "error: ..."); if
        the microphone is muted before the call, nothing is spoken and voice_ask
        returns "MIC_MUTED: ...". If the user starts speaking over the question
        (barge-in), playback stops and the interrupting speech is returned as
        "USER_SAID: ..." with fresh timing once uttered. If VOICE_ABORTED occurs
        before listening, no reply is awaited. Keep spoken replies short and
        conversational."""
        def run() -> str:
            if control_state.MIC_STATE.is_muted():
                raise voice_errors.MicMuted()
            started_at = time.time()
            try:
                say_impl(text, voice, rate)
            except voice_errors.VoiceInterrupted as exc:
                audit("VOICE_INTERRUPTED", action="ask", source=exc.source)
                if exc.source != "barge_in":
                    raise
                return listen_impl(timeout_seconds, min_created_at=started_at,
                                   action="ask")
            stop = ctx.stop_reason()
            if stop:
                raise voice_errors.VoiceAborted(stop)
            time.sleep(0.25)
            stop = ctx.stop_reason()
            if stop:
                raise voice_errors.VoiceAborted(stop)
            return listen_impl(timeout_seconds, min_created_at=started_at,
                               action="ask")

        return voice_call("ask", run)

    @mcp.tool()
    @guard
    def voice_set_voice(backend: str, voice: str = "") -> str:
        """Select the active local TTS backend and voice for later speech calls.

        backend: "sapi" (built-in Windows voices), "piper" (lightweight neural
        voices installed by scripts/install_voice.py) or "silero" (Silero
        v5_6_ru neural voices; optional CC BY-NC-SA model installed separately).
        voice: optional voice name/fragment for that backend; omit or pass an
        empty string to use the backend's default installed voice. SAPI accepts
        any SAPI description fragment; Piper/Silero require an installed voice
        listed by voice_status.tts_backends (for example baya or xenia).
        Persists the selection in voice-tts.json; applies to subsequent
        voice_say/voice_turn/queued utterances without restarting the server.
        Returns JSON {"backend": ..., "voice": ..., "available_voices": [...]}.
        Returns "error: ..." when the backend or requested voice is not
        installed (run scripts/install_voice.py to install optional voices).
        Works behind the same HUD/pause gate as other voice tools."""
        def run() -> str:
            selection = voice_tts.set_selection(backend, voice)
            audit("VOICE_SET_VOICE", backend=selection["backend"],
                  voice=selection["voice"])
            try:
                voice_tts.prewarm_async()
            except Exception:
                pass
            return json.dumps(selection, ensure_ascii=False)

        return voice_call("set_voice", run)

    @mcp.tool()
    def voice_status() -> str:
        """Report local voice setup without using the microphone or speakers (read-only).

        Returns JSON with Hex CLI/version, selected STT model/language, active TTS
        backend/voice, voices for each installed backend (`tts_backends` with
        availability, license and install hint), SAPI voices, default
        microphone/output, audio-busy/activity flags, and control state. Works
        even while paused or access-closed so the user/agent can troubleshoot setup."""
        data = voice.status()
        data["control_paused"] = control_state.STATE.is_paused()
        data["access_closed"] = control_state.STATE.is_closed()
        data["microphone_muted"] = control_state.MIC_STATE.is_muted()
        data["tts_rate"] = control_state.RATE_STATE.get()
        data["hud_visible"] = ctx.hud_visible()
        return json.dumps(data, ensure_ascii=False, indent=1)

    return {
        "voice_say": voice_say,
        "voice_listen": voice_listen,
        "voice_inbox": voice_inbox,
        "voice_turn": voice_turn,
        "voice_ask": voice_ask,
        "voice_set_voice": voice_set_voice,
        "voice_status": voice_status,
    }
