# Architecture

## Components

- `server.py` — MCP server `winframe` (32 tools). Loads lazily
  `uiautomation`, `mss`, `sounddevice`/NumPy (voice), and runs OpenCV/NumPy
  template matching in a short-lived subprocess (`find_on_screen`). All tools
  except read-only `control_status` and `voice_status` are wrapped by `_guard`:
  paused check, HUD-visible gate, fail-safe corner check, error normalization
  and activity heartbeat. `voice_inbox` returns queued background transcripts
  with age/timestamp; `voice_listen` waits only for new speech after the call
  by default (`include_queued=True` consumes the oldest queued item);
  `voice_listen`/`voice_ask` append `TIMING: age_seconds=..., said_at=...` to
  `USER_SAID`, so agents can reject stale queued speech as a fresh reply.
- `bginput.py` — background routes: UI Automation patterns, posted window
  messages, and a `borrow` fallback that temporarily uses the real input and
  restores the user's cursor/focus.
- `inputsim.py` — lightweight real input (mouse/Wheel/drag, US virtual-key
  mapping for hotkeys, Unicode `SendInput` text, silent window activation via
  `AttachThreadInput`/`SwitchToThisWindow`). Replaces PyAutoGUI.
- `overlay.py` — Win32 layered windows rendered with Pillow (3–4x
  supersampling): per-monitor edge glow, compact task/status HUD with
  Pause/Resume, Close-access, microphone mute/unmute, stop-speech and
  slower/faster speech-rate buttons, virtual `AI` cursor. Always visible while
  the server runs; excluded from screen capture.
- `killswitch.py` — shared `control-state.json` (`paused`, `closed`),
  `Ctrl+Alt+K` toggle/reopen, `Ctrl+Alt+Q` close, `Ctrl+Alt+M` microphone mute
  toggle, `Ctrl+Alt+S` speech interrupt, `MicState` (`voice-mute.json`,
  missing = unmuted, corrupt = muted), `RateState` (`voice-rate.json`, integer
  -10..10, missing/corrupt = 0), tray icon; the process stays connected when
  access is closed.
- `lifecycle.py` — session registry under `%LOCALAPPDATA%\winframe\sessions`
  (`PID` + process create-time markers), stale-marker cleanup, and
  `close_control()` (latches closed+paused, removes HUD/activity/voice markers).
  Each MCP server registers at start and unregisters in `finally`; when the last
  live session ends, control is released automatically. `release_control` lets
  the agent do the same explicitly before finishing a task.
- `voice.py` — local voice I/O. `speak` runs Windows SAPI in a short-lived
  helper process (`voice.py --tts-worker`) under `Local\WinFrameVoiceAudio`.
  A singleton background listener (`voice.py --daemon`, mutex
  `Local\WinFrameVoiceDaemon`) records 16 kHz mono audio with trailing-silence
  detection only while control is active, the HUD is visible and microphone
  input is unmuted; it transcribes each utterance through `hex transcribe`,
  deletes its WAV and appends the text to `voice-inbox.json` (newest 20,
  serialized by `Local\WinFrameVoiceInbox`). While speaking, the listener
  switches to a barge-in monitor: ~2 s of user speech sets
  `voice-interrupt.json` (or `Ctrl+Alt+S`/HUD button requests it directly),
  `speak` terminates the SAPI worker within one monitor tick and raises
  `VoiceInterrupted`, and the interrupting utterance is still captured and
  queued. Capture writes a transient `voice.json` `ambient` marker for the HUD
  (30 s heartbeat) and stops the stream on pause/close/HUD loss/mute.
  `listen` waits on the inbox; `inbox` drains it; `MicMuted` aborts only
  listening when the user mutes the microphone and never blocks TTS. Speech
  already captured before a mute is flushed instead of discarded: `_record_wav`
  and the barge-in monitor close the mic immediately but keep captured frames,
  `_daemon_transcribe_job` ignores mute for already captured audio (only
  pause/close/HUD loss cancel it), and `inbox`/`listen` return such queued
  messages while muted (waiting up to `MUTED_FLUSH_GRACE_SECONDS` for the
  in-flight transcription). Short speech fragments heard while TTS plays are
  held in `_TENTATIVE_CAPTURES` for `TENTATIVE_KEEP_SECONDS` (10 s) and flushed
  if the user presses microphone mute in that window. `speak` uses the
  persisted `RateState` when `rate` is None; explicit `rate` overrides once.
- `safety.py`, `resources.py`, `routing.py` — download/install command filter,
  process-kill safety, launch resource limits, message routing tables.
- `install/` — installer helper scripts and pinned Windows-MCP 0.9.1 patches.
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
- `voice-inbox.json` — shared queue of up to 20 background transcripts
  (`{id, text, created_at, duration}`), oldest first; serialized by
  `Local\WinFrameVoiceInbox` and consumed by `voice_inbox`/`voice_listen`.
- `voice-interrupt.json` — transient `{at, pid, source}` request that stops an
  in-flight SAPI utterance; written by barge-in, `Ctrl+Alt+S` or the HUD
  stop-speech button and removed by `speak` when it finishes.
- `voice-daemon.json` — listener `pid`, `started_at` and `code_mtime` stamp;
  `ensure_daemon` replaces a running listener whose `voice.py` version changed.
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
7. Voice uses only local engines: Hex on-device transcription and Windows SAPI
   speech. A singleton background listener captures only while control is
   active, the HUD is visible and microphone input is enabled; pause/close/HUD
   loss/mute closes the microphone within one ~50 ms audio block. TTS holds
   `Local\WinFrameVoiceAudio`; while it is held, the listener switches to
   barge-in monitoring and ~2 s of user speech (or the HUD stop button /
   `Ctrl+Alt+S`) stops playback; the interrupting utterance is queued.
   Transcribed utterances queue in `voice-inbox.json` (newest 20, each with
   `created_at`; `voice_inbox` reports `age_seconds`/`said_at` and
   `USER_SAID` includes `TIMING: age_seconds=..., said_at=...`). `voice_listen`
   defaults to speech captured after the call, so stale queue entries are not
   returned as fresh replies; `voice_ask` waits only for speech after its
   question. MCP is pull-based, so speech is handled when the agent calls
   `voice_inbox`/`voice_listen` (MCP cannot interrupt the model mid-turn for
   text generation, only stop its TTS). No audio or transcript leaves the PC.
8. Microphone mute (`Ctrl+Alt+M` / HUD button) is independent of pause/close:
   it closes the microphone within one ~50 ms block and stops the listener, but
   speech captured before the mute is still transcribed and queued (the worker
   ignores mute for already captured audio; only pause/close/HUD loss cancel
   it). `voice_inbox`/`voice_listen` return that queued speech even while muted;
   `voice_listen`/`voice_ask` raise `MIC_MUTED` only when nothing queued or
   captured arrives within a short flush grace. Desktop tools, `voice_say` and
   queued messages remain available; agents cannot unmute.
9. An agent must not leave control open when it disconnects: `release_control`
   latches closed+paused and hides HUD/glow/cursor, and the last MCP session to
   unregister triggers the same close automatically. Only the user can reopen
   access. The HUD is excluded from screenshots and hidden immediately on close.

## Latency budget (voice)

Typical time from end of user speech to a profile in the agent inbox:
`DEFAULT_SILENCE_SECONDS` (0.8 s trailing silence) + Hex local inference
(~0.55-0.7 s measured with the running Hex app) + 0.05 s inbox polling
(+0.25 s cooldown before `voice_ask` listens). The CLI wrapper `hex transcribe`
measured 0.67-0.87 s versus 0.54-0.62 s through the running Hex local API; it is
kept for compatibility. Longer perceived delays (age_seconds in the tens of
seconds) came from the agent not polling `voice_inbox` while busy, not from
audio capture: MCP is pull-based and cannot interrupt model text generation,
though it can stop TTS via barge-in.
