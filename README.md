# WinFrame MCP

A Windows desktop-control MCP for AI agents, built on the MIT-licensed
[`vantixia/windows-control-mcp`](https://github.com/vantixia/windows-control-mcp)
with a mandatory on-screen HUD, pause/close hotkeys, lightweight input layer,
batch tool, optional local voice I/O (Hex speech-to-text + Windows SAPI
text-to-speech) and a patched `Windows-MCP` companion for system tasks.

## For AI agents: install this tool

When the user gives you this repository URL and says **"install this tool"** /
**"установи этот утил"**, run from PowerShell (no interactive prompts):

```powershell
$dir = "$env:USERPROFILE\.local\share\winframe-mcp"
git clone https://github.com/Fridmak/winframe-mcp.git $dir
powershell -NoProfile -ExecutionPolicy Bypass -File "$dir\install.ps1"
```

Then restart OpenCode (or the MCP client) so the two servers reconnect.
`install.ps1` prints the exact next steps. Do not skip or edit the install script;
if it fails, report the error. Prerequisite: [`uv`](https://docs.astral.sh/uv/)
on `PATH` (or installed with `irm https://astral.sh/uv/install.ps1 | iex`).

After install the HUD panel is always visible while the control server runs.
If it shows **ПАУЗА**, the user must press `Ctrl+Alt+K` (or click «Продолжить»).

## What it provides

Two local MCP servers:

- **`winframe`** (34 tools): Windows desktop GUI control — screen
  screenshots (native 1:1 by default), mouse/keyboard (background window
  messages/UIA first, brief real-cursor fallback), UI Automation find/click,
  windows/programs, virtual AI cursor, edge glow + task HUD, `batch` for up to
  50 sequential actions in one call, clipboard-free Unicode input, optional
  local voice, and a hard gate: **every tool refuses while the HUD is not
  visible or control is paused**.
- **Voice tools** in `winframe`: while control is active, the HUD is visible
  and microphone input is enabled, a singleton background listener records
  utterances with trailing-silence detection (pauses up to 1.6 s stay inside
  one utterance; override with `WINFRAME_VOICE_SILENCE_SECONDS`, 0.4..5 s),
  transcribes them through the installed Hex app (local API with
  `hex transcribe` CLI fallback) and queues them in `voice-inbox.json`
  (newest 20), even while the agent is busy. The listener calibrates the
  background noise floor and applies a soft spectral gate before transcription,
  so steady ambient noise neither triggers listening nor pollutes transcripts.
  While the user is still speaking,
  a best-effort live partial transcript is refreshed about every half second
  from the last ~6 s of speech (prefixed with `… ` when truncated, so long
  monologues keep updating); the HUD shows `Слушаю: …`, and `voice_inbox`
  returns it in the non-consuming `live` field. In live dialogue `voice_turn(say="...", timeout_seconds=15)` is
  the preferred one-call turn: it first returns unconsumed speech from the last
  20 s (merged) or waits while a live partial is active, without speaking
  `say`; otherwise it speaks optional `say` and waits for the next complete
  utterance, returning immediately when it ends. The silence deadline is
  extended while a fresh live partial shows the user is still speaking
  (including during barge-in), plus a short grace for the final transcript, so
  long utterances do not time out mid-sentence. Use 8–15 s timeouts in
  dialogue and avoid 30 s waits. `voice_inbox` returns queued transcripts with
  `age_seconds` and `said_at`; `voice_listen` waits for and consumes NEW speech
  captured after the call (older queued items stay for `voice_inbox`;
  `include_queued=True` returns the oldest queued item); `voice_ask` is the
  older speak-question-then-listen wrapper (speech captured while the question
  is still playing counts); every `USER_SAID` result includes
  `TIMING: age_seconds=..., said_at=...` so stale queued speech is not mistaken
  for a fresh answer; `voice_say` speaks through the active local TTS backend,
  and `voice_say(wait=False)` returns `QUEUED: ...` immediately for ordered
  background playback while the agent keeps calling desktop tools and enqueuing
  more chunks (queue stops and clears on barge-in, manual stop, pause/close or
  HUD loss; `voice_status` reports `speech_queue_pending`). Windows SAPI is the
  built-in default; optional local neural backends (Piper or Silero) are
  installed on demand with `scripts/install_voice.py --voice silero-baya
  --accept-license` / `--voice piper-dmitri` into `%LOCALAPPDATA%\winframe\tts`
  (Silero `v5_6_ru` + runtime ~400 MB, license CC BY-NC-SA 4.0 non-commercial;
  Piper voice + runtime ~200 MB, denis/dmitri voices CC0, runtime GPL-3.0).
  Silero is kept warm in a persistent helper process: the ONNX engine loads and
  warms once per speaking WinFrame process (also prewarmed in the background
  when Silero is configured or selected), so later utterances skip the
  multi-second cold start; barge-in and pause still stop playback immediately.
  `voice_set_voice(backend, voice)` switches the persisted backend/voice at
  runtime without restart (fallback to SAPI if files are missing);
  `voice_status` reports Hex/model/microphone/daemon/inbox/rate and TTS
  backend/voice readiness with installed voices and licenses (read-only, works
  while paused).
  HUD «Медленнее»/«Быстрее» buttons adjust the persisted speech rate (-10..10,
  default 0 = normal), shown on the HUD and in `voice_status.tts_rate`;
  `voice_say`/`voice_ask`/`voice_turn` use that setting when `rate` is omitted.
  Audio stays on the PC and temporary WAVs are deleted. Pause, close, hidden
  HUD or microphone mute stops capture immediately; the HUD shows `Слушаю…` /
  `Говорю: …`. A separate HUD button and `Ctrl+Alt+M` toggle **only**
  microphone input: when muted, `voice_listen`, `voice_ask`, and `voice_turn`
  (with no recent speech) return `MIC_MUTED: ...` while desktop control and
  `voice_say` keep working; speech already captured before the mute is still
  transcribed and queued, so `voice_inbox`/`voice_listen`/`voice_turn` return
  it after the mute, and only the user can unmute.
  Barge-in stops playback after about 2 s of meaningful user speech:
  `voice_turn`/`voice_ask` return the interrupting speech, `voice_say` returns
  `VOICE_INTERRUPTED`, and the HUD «Прервать речь» button or `Ctrl+Alt+S` stops
  speech immediately.
  Short speech heard while TTS is playing is kept for 10 s; if the user presses
  microphone mute in that window, it is transcribed and queued too.
- **`winframe_system`** (8 system tools, patched Windows-MCP 0.9.1): `PowerShell`,
  `FileSystem`, `Registry`, `Process`, `Clipboard`, `Notification`, `Scrape`,
  `ControlStatus`. Built-in Windows-MCP desktop control and GUI tools are
  disabled; all system tools are gated on the same HUD + active state.

Safety / control model:

- `Ctrl+Alt+K` or the HUD button: pause/resume. While paused both MCP servers
  refuse tool calls.
- `Ctrl+Alt+M` or the HUD «Выключить микрофон» button: mute/unmute microphone
  input only. Control stays active and `voice_say` still speaks; `voice_listen`
  and `voice_ask` refuse with `MIC_MUTED` only when nothing captured before the
  mute is queued. The microphone closes immediately, but speech already
  captured is still transcribed and delivered through `voice_inbox` /
  `voice_listen`. The choice persists across pauses/restarts (`voice-mute.json`);
  only the user can toggle it.
- `Ctrl+Alt+S` or the HUD «Прервать речь» button: stop the current spoken reply
  immediately. The background listener also stops playback after ~2 s of
  meaningful user speech (barge-in).
- Finishing / disconnect: the agent calls `release_control` when its desktop task
  is done, which latches access closed+paused and hides the HUD/glow/cursor so the
  screen is free. The same release happens automatically when the last connected
  MCP server session ends; only the user can reopen (Ctrl+Alt+K, tray icon or the
  next tool's access dialog).
- `Ctrl+Alt+Q` or «Закрыть доступ»: latch closed+paused, clear tasks and hide
  the HUD/glow, but **keep the server connected**. Both MCP servers refuse tools
  while closed. The next tool call from an agent shows the user a topmost Yes/No
  access request dialog (default No, 90s timeout). Only the user's Yes reopens
  access (HUD returns, the requested call runs); No keeps it closed.
- `Ctrl+Alt+K` / tray icon: pause/resume, or reopen after `Ctrl+Alt+Q`. No
  OpenCode restart needed.
- HUD and edge glow are excluded from agent screenshots (`WDA_EXCLUDEFROMCAPTURE`).
- The agent's virtual cursor never moves the user's pointer.
- Memory-friendly: heavy `opencv`/`numpy` template matching runs in a short-lived
  helper process; `uiautomation`/`mss` load lazily; logs rotate at 256 KB.

## Manual install / options

```powershell
git clone https://github.com/Fridmak/winframe-mcp.git "$env:USERPROFILE\.local\share\winframe-mcp"
cd "$env:USERPROFILE\.local\share\winframe-mcp"
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

`install.ps1` options: `-SkipTests`, `-NoOpenCodeConfig`, `-NoReinstallSystemMcp`.

It performs:

1. creates `.venv` with Python 3.14 via `uv` and installs `requirements.txt`;
2. installs `windows-mcp==0.9.1` with `uv tool install` and applies
   `install/apply_windows_mcp_patch.py` (HUD gate, PATH executable resolution,
   updated tool instructions, `~/.windows-mcp/config.toml`);
3. merges both servers into `~/.config/opencode/opencode.json` (backup kept as
   `.bak-mcp-install`; existing keys are preserved) and copies the bundled
   agent skill to `~/.config/opencode/skills/winframe/SKILL.md`;
4. runs the test suite (191 tests).

## Requirements

- Windows 10/11 x64, PowerShell 5.1+
- [`uv`](https://docs.astral.sh/uv/)
- Internet access during install (Python packages and Windows-MCP 0.9.1)
- No administrator rights needed for the default per-user install.
- Optional voice input: [Hex for Windows](https://anoma.ly/hex/windows) installed
  with a local speech model. `install.ps1` does not install Hex or download
  models. `voice_say` needs only built-in Windows SAPI voices by default;
  optional Piper/Silero neural voices are installed separately on request with
  `scripts/install_voice.py --voice <target>` (Silero requires
  `--accept-license` for its CC BY-NC-SA 4.0 non-commercial license). The
  background listener, `voice_inbox`, `voice_listen`, `voice_turn` and
  `voice_ask` need a working `hex transcribe` (the running Hex app's local API
  is used first for speed; the CLI is the fallback). By default the model and
  language come from Hex's settings (`gigaam_v3` / `ru` when absent); override
  with `WINFRAME_VOICE_MODEL` / `WINFRAME_VOICE_LANGUAGE`, or point
  `WINFRAME_HEX` at `hex.com`. `WINFRAME_VOICE_SILENCE_SECONDS` tunes how long
  a pause may last before the utterance ends (default 1.6).

## Updating / maintaining patches

`winframe` is this repository's own code. `Windows-MCP` is an external
package: its patches live in `install/windows_mcp_patches/` and are applied by
`install/apply_windows_mcp_patch.py`; an external `uv tool upgrade` overwrites
them, so rerun the patch script after upgrading (version is pinned to 0.9.1).

State files live in `%LOCALAPPDATA%\winframe`:
`control-state.json`, `hud.json`, `activity.json`, `hud-pos.json`, transient
`voice.json`, `voice-live.json` (in-progress partial transcript) and
`voice-tmp/` (temporary WAVs are deleted after each call and stale recordings
older than 1 h are cleaned at server startup), persistent
`voice-mute.json` (user microphone mute), `voice-rate.json` (persisted SAPI
speech rate), `voice-tts.json` (persisted TTS backend/voice selection),
`tts/` (optional Piper/Silero runtime and models, installed on demand),
`voice-inbox.json` (shared queue of
up to 20 background transcripts), `voice-speech-queue.json` (transient ordered
async speech queue), transient `voice-interrupt.json` (stop
request) and `voice-daemon.json` (listener pid/code stamp used to replace a
stale listener after updates), `voice-daemon.log` (daemon diagnostics), plus `sessions/` markers for connected MCP server
processes and tray icons. `actions.log` in the repo directory is rotated
automatically.

## Limitations

- UAC/secure desktop, elevated windows, anti-cheat/kernel-protected apps and DRM
  are not bypassed.
- `downloads/installs` via GUI actions require user approval through
  `privileged_action`; system tools respect the same HUD/pause gate.
- `close_program` / `window_action close` refuse host-capable names unless a
  specific non-protected window/PID is targeted; `claude.exe` and system
  processes are always protected.
- Native screenshots are 1:1 with screen pixels by default; pass `max_width` to
  shrink (then use `coords="screenshot"` or scale by the note).
- Voice recognition uses Hex's local model and needs the Hex app; speech output
  uses installed Windows SAPI voices (Russian Irina when present). Speaker
  playback can echo into a microphone, so headphones give the best results;
  during `voice_say` the listener switches to barge-in monitoring, so speaker
  echo can stop speech early on loud speakers. Voice tools require active
  control with a visible HUD. While the microphone is enabled, the background
  listener runs continuously (no wake word) and queues speech, with partial
  text visible while the user is still speaking, but MCP cannot interrupt the
  model mid-turn: queued speech is handled when the agent calls `voice_inbox`
  between steps or at the end of its turn. Microphone mute
  (`Ctrl+Alt+M` / HUD button) persists until toggled and does not pause desktop
  control or `voice_say`.

## Development

```powershell
uv venv --python 3.14 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest -q tests
```

MIT License. Original base: Copyright (c) 2026 dreamer1eh and vantixia.
Companion `Windows-MCP` is MIT by CursorTouch.
