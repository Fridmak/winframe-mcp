# Architecture

## Components

- `server.py` — MCP server `winframe` (34 tools): desktop GUI control,
  helper overlays and session lifecycle wiring. Loads lazily `uiautomation`,
  `mss`, and runs OpenCV/NumPy template matching in a short-lived subprocess
  (`find_on_screen`). All tools except read-only `control_status` and
  `voice_status` are wrapped by `_guard`: paused check, HUD-visible gate,
  fail-safe corner check, error normalization and activity heartbeat. Voice
  tools are defined in `voice_tools.py` and registered onto this server.
- `paths.py` — single source of runtime file locations under
  `%LOCALAPPDATA%\winframe`; modules access them through the `paths` module so
  tests can redirect locations consistently.
- `control_state.py` — shared persisted state: `ControlState`
  (`control-state.json`), `MicState` (`voice-mute.json`), `RateState`
  (`voice-rate.json`), `request_speech_interrupt` (`voice-interrupt.json`) and
  `clear_runtime_files()`.
- `winproc.py` — Windows process/mutex helpers: named-mutex context manager,
  mutex probe, hidden-console subprocess runner with stop checks and timeout
  termination.
- `atomic_io.py` — atomic JSON writer using process/thread-unique temp files so
  concurrent server processes cannot interleave writes to shared state files.
- `bginput.py` — background routes: UI Automation patterns, posted window
  messages, and a `borrow` fallback that temporarily uses the real input and
  restores the user's cursor/focus.
- `inputsim.py` — lightweight real input (mouse/Wheel/drag, US virtual-key
  mapping for hotkeys, Unicode `SendInput` text, silent window activation via
  `AttachThreadInput`/`SwitchToThisWindow`). Replaces PyAutoGUI.
- `overlay.py` — Win32 layered-window plumbing and message loop (DIB push,
  edge-glow windows, virtual `AI` cursor, HUD interaction); all Pillow drawing
  lives in `overlay_render.py` (HUD card/buttons, edge strips, cursor sprite).
  HUD is compact with Pause/Resume, Close-access, microphone, stop-speech and
  slower/faster speech-rate buttons; captured-excluded, topmost, never focused.
- `overlay_render.py` — pure Pillow rendering for HUD, edge strips and cursor
  plus HUD voice-line formatting; no Win32 state, easy to test and restyle.
- `killswitch.py` — global hotkey/tray controller only: `Ctrl+Alt+K`
  toggle/reopen, `Ctrl+Alt+Q` close, `Ctrl+Alt+M` microphone mute toggle,
  `Ctrl+Alt+S` speech interrupt; state comes from `control_state.py`.
- `lifecycle.py` — session registry under `%LOCALAPPDATA%\winframe\sessions`
  (`PID` + process create-time markers), stale-marker cleanup, and
  `close_control()` (latches closed+paused, removes HUD/activity/voice markers).
  Each MCP server registers at start and unregisters in `finally`; when the last
  live session ends, control is released automatically. `release_control` lets
  the agent do the same explicitly before finishing a task.
- Voice/audio modules:
  - `voice_errors.py` — `VoiceError`, `VoiceAborted`, `VoiceInterrupted`,
    `NoSpeech`, `MicMuted`.
  - `voice_store.py` — activity marker (`voice.json`), live partial marker
    (`voice-live.json`), inbox queue persistence under
    `Local\WinFrameVoiceInbox`, daemon status file, temp-WAV cleanup.
  - `voice_audio.py` — `sounddevice` capture, noise-floor calibration and soft
    spectral noise gate before transcription, VAD utterance recording with
    `flush_on_mute`, periodic `on_partial` snapshots for live text,
    `trim_partial_frames` bounding partials to the last 6 s
    (`PARTIAL_WINDOW_SECONDS`, snapshots every `PARTIAL_INTERVAL_SECONDS` = 0.5 s), WAV encoding. Trailing silence defaults to
    1.6 s (`DEFAULT_SILENCE_SECONDS`, overridable via
    `WINFRAME_VOICE_SILENCE_SECONDS`, 0.4..5 s) so natural pauses do not split
    an utterance.
  - `voice_engine.py` — Hex model/language resolution from env/Hex settings,
    Hex CLI discovery, fast local API transcription (`POST /transcriptions`
    with the owner-only discovery token) with busy retries (`queue-full`,
    `busy`, `model-not-ready`, HTTP 429), best-effort partial transcription,
    and `transcribe` via `winproc.run_monitored` as CLI fallback (also retried
    when Hex reports another transcription in progress).
  - `voice_backends.py` — optional local neural TTS providers under
    `paths.TTS_DIR`: Piper and Silero backend discovery/paths, installed voice
    listing, voice matching/defaults, synthesis commands (`piper_tts` /
    `silero-onnx` with SSML prosody rate for Silero and length-scale for Piper),
    a persistent warmed Silero helper client (`voice_synth_worker.py` under the
    TTS venv), interruptible WAV playback through sounddevice with stop polling,
    and `describe_backends()` for diagnostics. Silero v5_6_ru is CC BY-NC-SA
    4.0 (non-commercial) and never bundled.
  - `voice_synth_worker.py` — self-contained JSON-line helper process launched
    with the optional TTS venv Python; caches the loaded/warmed Silero engine
    across requests and writes WAVs on demand. Owned and terminated by its
    WinFrame parent (barge-in, abort or exit closes stdin/terminates).
  - `voice_tts.py` — TTS worker dispatch (`--tts-worker --backend ...`), speech
    request validation (`validate_speech_request`), `resolve_selection` /
    `set_selection` over persisted `voice-tts.json` with SAPI fallback, SAPI
    helper process, voice listing, `speak` orchestration, audio mutex, rate
    mapping, manual/barge-in interrupt handling and background Silero prewarm.
  - `voice_speech.py` — persistent ordered background speech queue
    (`voice-speech-queue.json`, mutexes `Local\WinFrameSpeechQueue` /
    `Local\WinFrameSpeechWorker`) and singleton `voice.py --speech-worker`
    process that speaks items sequentially via `voice_tts.speak`, retries when
    the audio lock is busy, and clears the queue on interrupt/abort/pause/close.
    Backs `voice_say(wait=False)` (`QUEUED: ...`).
  - `voice_daemon.py` — singleton background listener (`--daemon`, mutex
    `Local\WinFrameVoiceDaemon`): ambient capture, HUD heartbeat, barge-in
    monitor, one-slot live partial transcription (0.5 s snapshots from the last
    `PARTIAL_WINDOW_SECONDS` = 6 s of speech, `… ` prefix when truncated,
    generation-guarded so stale jobs cannot overwrite newer speech, also
    published during barge-in), tentative short captures, async final
    transcription jobs into the inbox (serialized behind `_PARTIAL_LOCK` so
    they never race a partial transcription for Hex), stale-version replacement
    via `voice-daemon.json`.
  - `voice.py` — thin facade and CLI dispatcher:
    `inbox`/`listen_message`/`validate_listen_timeout`/`status`/
    `cleanup_startup`, CLI modes `--tts-worker`, `--tts-voices`,
    `--speech-worker`, `--daemon`.
  - `voice_tools.py` — MCP voice tool registration (`voice_turn`, `voice_say`,
    `voice_listen`, `voice_inbox`, `voice_ask`, `voice_set_voice`,
    `voice_status`), timing
    metadata, recent-turn queue merging, timeout validation and error mapping,
    using callbacks for gate/audit/HUD visibility. `voice_turn` is the preferred
    one-call dialogue tool: it returns recent unconsumed speech (20 s window,
    merged) or waits while a live partial is active without speaking `say`,
    otherwise speaks optional `say` and waits for the next complete utterance
    using a 15 s default timeout (8-15 s recommended in dialogue).
- `safety.py`, `resources.py`, `routing.py` — download/install command filter,
  process-kill safety, launch resource limits, message routing tables.
- `install/` — installer helper scripts, the pinned Windows-MCP 0.9.1 patches,
  and `register_opencode.py`, which also copies the bundled skill
  `skills/winframe/SKILL.md` to `~/.config/opencode/skills/winframe/SKILL.md`.
- `scripts/install_voice.py` — on-demand installer for optional TTS runtimes and
  voices under `%LOCALAPPDATA%\winframe\tts` (`piper-dmitri` etc. or
  `silero-baya --accept-license`), writes `voice-tts.json`, removes cache zips
  after install and prints installed voices/sizes.
- `skills/winframe/SKILL.md` — OpenCode agent skill for WinFrame desktop and
  live voice-dialogue workflows (HUD/control rules, `voice_turn` usage,
  timeout guidance and stopping conditions).
- Windows-MCP (separate MIT package, `windows-mcp==0.9.1`) supplies system
  tools and is gated by `install/windows_mcp_patches/_panel_gate.py` (visible
  `WinFrameHud` window + unpaused `control-state.json`).

## State and data

`%LOCALAPPDATA%\winframe`:
- `control-state.json` — `{paused, changed_at}`, fail-closed when corrupt.
- `hud.json` — title/tasks/active/target, written by `update_hud`.
- `activity.json` — heartbeat/target written on actions.
- `hud-pos.json` — saved HUD position.
- `voice.json` — transient voice activity marker (`speaking`, `ambient`,
  `listening`, `transcribing`) read by the HUD; the background listener writes
  `ambient` with a 30 s heartbeat while capturing; removed on finish/abort/close,
  cleared at startup only when the audio lock is free (so another workspace's
  active voice marker survives), and markers older than 180 s are ignored.
- `voice-mute.json` — persistent user microphone mute flag (`{muted, changed_at}`,
  missing = unmuted, corrupt = muted fail-safe); toggled only by the user via
  `Ctrl+Alt+M` or the HUD microphone button and preserved across pauses/restarts.
- `voice-rate.json` — persistent SAPI speech rate
  (`{rate, changed_at}`, -10..10, missing/corrupt = 0); adjusted by the HUD
  «Медленнее»/«Быстрее» buttons; shown on the HUD and in `voice_status.tts_rate`.
- `voice-tts.json` — persistent TTS backend/voice selection
  (`{backend: sapi|piper|silero, voice, changed_at}`, missing/corrupt = SAPI);
  changed by `voice_set_voice` or `scripts/install_voice.py`.
- `tts/` — optional local neural TTS runtimes and models
  (`venv/`, `models/piper`, `models/silero/v5_6_ru`); SAPI default needs no
  files. Silero `v5_6_ru` bundle + runtime ~398 MB on disk.
- `voice-live.json` — transient in-progress partial transcript
  (`{text, started_at, updated_at, pid}`) refreshed by the daemon while the
  user speaks; considered stale after 5 s. Returned non-consumptively as
  `voice_inbox.live` and shown on the HUD as `Слушаю: …`.
- `voice-inbox.json` — shared queue of up to 20 background transcripts
  (`{id, text, created_at, duration}`), oldest first; serialized by
  `Local\WinFrameVoiceInbox` and consumed by `voice_inbox`/`voice_listen`.
- `voice-speech-queue.json` — transient ordered queue of async speech items
  (`{id, text, voice, rate, created_at}`, at most 30) consumed by the singleton
  `voice.py --speech-worker`; cleared on barge-in, manual stop, pause/close or
  HUD loss and removed by `clear_runtime_files`.
- `voice-interrupt.json` — transient `{at, pid, source}` request that stops an
  in-flight SAPI utterance; written by barge-in, `Ctrl+Alt+S` or the HUD
  stop-speech button and removed by `speak` when it finishes.
- `voice-daemon.json` — listener `pid`, `started_at` and `code_mtime` stamp;
  `ensure_daemon` replaces a running listener whose voice module code changed.
- `voice-daemon.log` — diagnostic lines for unexpected capture/barge-in
  errors (rotated at 64 KiB) to make listener failures visible without stderr.
- `sessions/session-<pid>.json` — connected MCP server marker (`pid`,
  `create_time`, `started_at`); removed on clean disconnect and stale PIDs are
  cleaned on startup/scan. Closing the last live session calls `close_control`.
- `voice-tmp/` — short-lived WAV recordings; each file is deleted in `finally`
  and leftovers older than 1 h are removed at server startup.
- `tray-active.ico`, `tray-paused.ico`.
- `close.request` — transient marker from HUD Close button to killswitch.

`actions.log` in the install directory is rotated by `RotatingFileHandler`
(256 KB, 2 backups). Stale HUD/activity/request files are removed on server
start; only voice WAV leftovers older than 1 h are removed, leaving another
workspace's active recording untouched.

## Invariants

1. No `winframe` or `winframe_system` tool executes unless the HUD window is
   visible and the kill switch state is not paused.
2. `Ctrl+Alt+Q` latches paused+closed and hides the HUD/glow without exiting
   `winframe`; both MCP servers stay connected and refuse tools. A
   guarded tool call while closed shows the user a default-No Yes/No access
   request dialog; only the user's Yes reopens access (and the call proceeds).
3. HUD/edge/cursor overlays use `WDA_EXCLUDEFROMCAPTURE` and never become the
   foreground window; user pointer is never moved by the virtual cursor.
4. `find_on_screen` executes OpenCV off-process so the idle server stays small.
5. Overlay/input scripts must not inject synthetic Alt taps for focus
   (WinUI apps show access-key badges otherwise).
6. OpenCode starts one MCP server process per workspace, so several
   `winframe` processes may run concurrently. Only the owner of the
   `Local\WinFrameOverlayOwner` mutex creates the HUD/edge glow; other
   processes forward virtual-cursor moves through `cursor.json`, share
   `hud.json`/`activity.json`/`voice.json`, and check HUD visibility by class
   name. If the owner exits, a watchdog promotes another server process within
   ~2 s. HUD dragging polls the mouse button instead of `SetCapture`, so user
   drags cannot capture the agent's synthetic mouse input.
7. Voice uses only local engines: Hex on-device transcription and local TTS
   (Windows SAPI by default; optional Piper/Silero providers installed under
   `paths.TTS_DIR` by `scripts/install_voice.py`; configured backend falls back
   to SAPI when files are missing). `voice_set_voice` persists backend/voice in
   `voice-tts.json` and applies to later `voice_say`/`voice_turn`/queued speech.
   Silero v5_6_ru is CC BY-NC-SA 4.0 (non-commercial) and is never bundled in
   the repository. A singleton background listener captures only while control is
   active, the HUD is visible and microphone input is enabled; pause/close/HUD
   loss/mute closes the microphone within one ~50 ms audio block. TTS holds
   `Local\WinFrameVoiceAudio`; while it is held, the listener switches to
   barge-in monitoring and ~2 s of user speech (or the HUD stop button /
   `Ctrl+Alt+S`) stops playback; the interrupting utterance is queued.
   Transcribed utterances queue in `voice-inbox.json` (newest 20, each with
   `created_at`; `voice_inbox` reports `age_seconds`/`said_at` and
   `USER_SAID` includes `TIMING: age_seconds=..., said_at=...`). The endpoint
   waits 1.6 s of trailing silence by default so natural pauses stay inside one
   utterance; while speech is active the daemon refreshes a one-slot best-effort
   partial transcript (`voice-live.json`, HUD `Слушаю: …`, `voice_inbox.live`).
   Final transcription prefers the running Hex local API with CLI fallback.
   `voice_listen` defaults to speech captured after the call, so stale queue
   entries are not returned as fresh replies; `voice_ask` waits only for speech
   captured after its question started (including speech during TTS).
   `voice_turn` is the preferred dialogue turn: it first consumes unconsumed
   inbox messages from the last 20 s (merged, even while muted) or waits for a
   live partial without speaking `say`, otherwise speaks optional `say` and
   waits for fresh speech from the turn start (barge-in and speech during TTS
   count). The silence deadline is extended while a fresh live partial is
   active (barge-in publishes partials too) plus `FINAL_TRANSCRIPT_GRACE_SECONDS`
   (15 s) for the final transcript, so long utterances never time out
   mid-speech. Final transcription waits for any in-flight partial job and
   retries Hex busy responses (`queue-full`/`busy`) in both the local API and
   CLI paths. MCP is pull-based, so speech is handled when the agent calls
   `voice_turn`/`voice_inbox`/`voice_listen` (MCP cannot interrupt the model
   mid-turn for text generation, only stop its TTS). No audio or transcript
   leaves the PC.
8. Microphone mute (`Ctrl+Alt+M` / HUD button) is independent of pause/close:
   it closes the microphone within one ~50 ms block and stops the listener, but
   speech captured before the mute is still transcribed and queued
   (`voice_audio.record_wav` / `voice_daemon.barge_in_monitor` flush frames and
   `voice_daemon.transcribe_job` ignores mute for already captured audio; only
   pause/close/HUD loss cancel it). `voice_inbox`/`voice_listen`/`voice_turn`
   return that speech even while muted; `voice_listen`/`voice_ask` raise
   `MIC_MUTED` only when nothing queued or captured arrives within a short
   flush grace, and `voice_turn` only when it has no recent unconsumed speech.
   Desktop tools, `voice_say` and queued messages remain available; agents
   cannot unmute.
   Short fragments heard while TTS plays stay in `TENTATIVE_CAPTURES` for 10 s
   and are flushed on mute. `voice_tts.speak` uses persisted `RateState` when
   `rate` is None; an explicit rate overrides once.
9. An agent must not leave control open when it disconnects: `release_control`
   latches closed+paused and hides HUD/glow/cursor, and the last MCP session to
   unregister triggers the same close automatically. Only the user can reopen
   access. The HUD is excluded from screenshots and hidden immediately on close.

## Latency budget (voice)

Typical time from end of user speech to a finished utterance in the inbox:
`endpoint_silence_seconds()` (default 1.6 s trailing silence; natural pauses
shorter than that do not split speech, override with
`WINFRAME_VOICE_SILENCE_SECONDS`) + Hex local transcription (~0.5-0.8 s
measured through the running Hex app's local API, with `hex transcribe` CLI
fallback ~0.67-0.87 s) + 0.05 s inbox polling (+0.25 s cooldown before
`voice_turn`/`voice_ask` listens). `voice_turn` returns pending speech from the
last 20 s immediately without a cooldown, so interruptions heard while the
agent was thinking do not add latency. While the user is still speaking, live partials refresh
every `PARTIAL_INTERVAL_SECONDS` (0.5 s) from the last
`PARTIAL_WINDOW_SECONDS` (6 s) of speech in a single background slot, so no
extra model work piles up if inference is slower and the HUD stays about a
second behind the speaker. Longer perceived
delays (age_seconds in the tens of seconds) came from the agent not polling
`voice_inbox` while busy, not from audio capture: MCP is pull-based and cannot
interrupt model text generation, though it can stop TTS via barge-in.
