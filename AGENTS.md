# Agent notes

This repository is an installable Windows MCP package, not a library to embed.

## Install contract

When the user says "установи этот утил: <this repo URL>" or "install this tool":

1. Clone to `$env:USERPROFILE\.local\share\winframe-mcp` (or any folder).
2. Run `powershell -NoProfile -ExecutionPolicy Bypass -File "<clone>\install.ps1"`.
3. Do not mock or bypass the installer; report any prerequisite/error verbatim.
4. Restart OpenCode after install, then tell the user:
   - the HUD panel is mandatory while control is active;
   - `Ctrl+Alt+K` pauses/resumes/reopens, `Ctrl+Alt+Q` closes access (hides HUD
     and keeps the server connected; the next tool call asks the user via a
     Yes/No dialog for permission), and `Ctrl+Alt+M` mutes/unmutes only the
     microphone (voice input); `Ctrl+Alt+S` stops the current spoken reply;
   - press `Ctrl+Alt+K` if the panel shows ПАУЗА.

## Runtime rules for agents using the MCP

- Every `winframe` and `winframe_system` tool refuses while the HUD is not
  visible or control is paused. Do not try to work around that via shell.
- Voice tools (`voice_turn`, `voice_say`, `voice_listen`, `voice_ask`,
  `voice_inbox`, `voice_set_voice`) stay behind the same HUD/pause/close gate
  and are local-only (Hex transcription + Windows SAPI by default). Optional
  Piper/Silero neural voices are installed on user request with
  `scripts/install_voice.py --voice silero-baya --accept-license` (Silero is
  CC BY-NC-SA 4.0 non-commercial; ask the user first) or `--voice piper-dmitri`
  and selected at runtime via `voice_set_voice`; `voice_status.tts_backends`
  lists installed backends/voices/licenses and stored files stay under
  `%LOCALAPPDATA%\winframe\tts`. For streaming narration while continuing
  desktop/browser work, call `voice_say(..., wait=False)`: it returns
  `QUEUED: ...` immediately, a singleton speech worker plays chunks in order,
  and the queue clears on barge-in, manual stop, pause/close or HUD loss;
  `voice_say(wait=True)` (default) still blocks until playback finishes. In
  live voice dialogue use
  `voice_turn(say="...", timeout_seconds=15)` as the single call per turn: it
  first returns unconsumed speech from the last 20 s (merged) or waits while a
  live partial shows the user is still speaking, without speaking `say`;
  otherwise it speaks optional `say` and waits for the next complete utterance.
  Keep `timeout_seconds` 8-15 in dialogue and avoid 30 s waits. The silence
  deadline pauses while a fresh live partial shows the user is still speaking
  (including barge-in) and keeps a short grace for the final transcript, so
  long utterances do not time out mid-sentence. Use
  `voice_inbox` between long desktop task steps, to peek, or to drain older
  entries, and handle queued messages before continuing.
  Natural pauses up to ~1.6 s stay inside one utterance
  (`WINFRAME_VOICE_SILENCE_SECONDS` overrides it); while the user speaks,
  `voice_inbox.live` carries the fresh partial transcript. Keep spoken turns
  short, ask one question per turn, never speak
  secrets, and stop on `VOICE_ABORTED`. Check `age_seconds`/`said_at` in
  `voice_inbox` and in every `USER_SAID` result: old queued speech is not a
  fresh answer, and `voice_listen` by default ignores older queued items (use
  `include_queued=True` only when intentionally reading the queue).
  Barge-in stops TTS after ~2 s of user speech or via HUD «Прервать речь» /
  `Ctrl+Alt+S`: `voice_turn`/`voice_ask` return the interrupting speech;
  `VOICE_INTERRUPTED` from `voice_say` means read it with `voice_turn`,
  `voice_inbox`, or `voice_listen`.
  Microphone mute is user-only (`Ctrl+Alt+M` / HUD button): it closes the mic
  immediately, but speech captured before the mute is still transcribed and
  queued; read it with `voice_inbox`/`voice_listen` (or `voice_turn`'s recent
  check) even while muted. `MIC_MUTED` means nothing queued was captured; do
  not retry listening. `voice_say` and desktop control still work. The HUD
  «Медленнее»/«Быстрее» buttons set the user's persisted speech rate; omit
  `rate` to honor it and do not override it unless the user explicitly asks for
  faster or slower speech. Short speech during TTS is held for 10 s and queued
  if the user then mutes. `voice_status` is read-only and works while paused
  for setup checks.
- **Finishing:** call `release_control` when the desktop task is complete or
  before ending your reply when no more desktop tools are needed. It closes
  access, hides the HUD/glow/pointer and frees the screen. Only the user can
  reopen; the server also releases control when its last MCP session ends.
- Prefer `batch` for repetitive UI sequences and one verification screenshot
  afterwards; prefer `screenshot(window=...)` / `region=...` for checks.
- Do not resume control yourself; only the user presses `Ctrl+Alt+K` / the
  HUD button.

## Development

- `pytest` must stay green; tests live in `tests/`. Voice tests use a fake
  audio stream and never open real microphones or speakers.
- `voice_daemon.py` uses the running Hex local API for fast/partial
  transcription with `hex transcribe` CLI fallback, `voice_speech.py` owns the
  async TTS queue worker, `voice_backends.py` drives optional Piper/Silero
  synthesis and keeps Silero warm in a persistent `voice_synth_worker.py` helper
  under the TTS venv, and `voice_tts.py` runs short-lived `voice.py --tts-worker`
  helpers for SAPI/Piper while routing Silero to the warm helper (plus
  background prewarm); `sounddevice` is pinned in `requirements.txt`. Modules
  access runtime paths through `paths` and shared state through `control_state`
  rather than importing each other's globals.
- The OpenCode skill for agents using this MCP lives in
  `skills/winframe/SKILL.md`; `install/register_opencode.py` copies it to
  `~/.config/opencode/skills/winframe/SKILL.md` during install.
- Windows-MCP patches are version-pinned to 0.9.1 in
  `install/apply_windows_mcp_patch.py`; keep idempotency.
