# Architecture

## Components

- `server.py` — MCP server `winframe` (30 tools). Loads lazily
  `uiautomation`, `mss`, `sounddevice`/NumPy (voice), and runs OpenCV/NumPy
  template matching in a short-lived subprocess (`find_on_screen`). All tools
  except read-only `control_status` and `voice_status` are wrapped by `_guard`:
  paused check, HUD-visible gate, fail-safe corner check, error normalization
  and activity heartbeat.
- `bginput.py` — background routes: UI Automation patterns, posted window
  messages, and a `borrow` fallback that temporarily uses the real input and
  restores the user's cursor/focus.
- `inputsim.py` — lightweight real input (mouse/Wheel/drag, US virtual-key
  mapping for hotkeys, Unicode `SendInput` text, silent window activation via
  `AttachThreadInput`/`SwitchToThisWindow`). Replaces PyAutoGUI.
- `overlay.py` — Win32 layered windows rendered with Pillow (3–4x
  supersampling): per-monitor edge glow, compact task/status HUD with
  Pause/Resume, Close-access and microphone mute/unmute buttons, virtual `AI`
  cursor. Always visible while the server runs; excluded from screen capture.
- `killswitch.py` — shared `control-state.json` (`paused`, `closed`),
  `Ctrl+Alt+K` toggle/reopen, `Ctrl+Alt+Q` close, `Ctrl+Alt+M` microphone mute
  toggle, `MicState` (`voice-mute.json`, missing = unmuted, corrupt = muted),
  tray icon; the process stays connected when access is closed.
- `voice.py` — local voice I/O: `speak` runs Windows SAPI in a short-lived
  helper process (`voice.py --tts-worker`); `listen` records 16 kHz mono audio
  with trailing-silence detection, transcribes through `hex transcribe` using
  the installed Hex model, writes a transient `voice.json` marker for the HUD
  and deletes its temporary WAV. A named mutex `Local\WinFrameVoiceAudio`
  serializes audio across all server processes; `stop_check` aborts TTS or
  microphone capture on pause/close/hidden HUD, while `MicState` aborts only
  listening (`MicMuted`) when the user mutes the microphone and never blocks TTS.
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
- `voice.json` — transient voice activity marker (`speaking`, `listening`,
  `transcribing`) read by the HUD; removed on finish/abort/close, cleared at
  startup only when the audio lock is free (so another workspace's active voice
  marker survives), and markers older than 180 s are ignored.
- `voice-mute.json` — persistent user microphone mute flag (`{muted, changed_at}`,
  missing = unmuted, corrupt = muted fail-safe); toggled only by the user via
  `Ctrl+Alt+M` or the HUD microphone button and preserved across pauses/restarts.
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
7. Voice tools use only local engines: Hex on-device transcription and Windows
   SAPI speech. They obey the same HUD-visible, unpaused, access-open gate;
   pause/close/hidden HUD aborts playback and closes the microphone within one
   ~50 ms audio block. The cross-process audio mutex allows one utterance or
   recording at a time, and no audio or transcript leaves the machine.
   Microphone mute (`Ctrl+Alt+M` / HUD button) is independent of pause/close:
   it aborts recording with `MIC_MUTED` and blocks `voice_listen`/`voice_ask`,
   while desktop tools and `voice_say` remain available; agents cannot unmute.
