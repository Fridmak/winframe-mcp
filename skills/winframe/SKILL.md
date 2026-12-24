---
name: winframe
description: "Drive the user's Windows desktop through the WinFrame MCP servers (winframe + winframe_system): HUD-gated screenshots, batch mouse/keyboard/UI Automation input, windows and programs, task panel, and local voice dialogue (voice_turn, voice_say, voice_inbox, voice_listen, voice_ask, voice_set_voice). Use for any Windows GUI task, screenshot, app/window control, or live hands-free voice conversation with the user."
---

# WinFrame MCP

WinFrame exposes two local MCP servers:

- `winframe` — screenshots, mouse/keyboard input, UI Automation, windows and
  programs, the on-screen task HUD, and local voice I/O.
- `winframe_system` — patched Windows-MCP system tools (`PowerShell`,
  `FileSystem`, `Registry`, `Process`, `Clipboard`, `Notification`, `Scrape`,
  `ControlStatus`).

Every tool in both servers is gated on the HUD being visible and control being
active. Do not work around a refusal with shell commands.

## Control model and hotkeys

- The on-screen HUD is mandatory while control is active. The agent's virtual
  cursor never moves the user's pointer, and HUD/edge overlays are excluded
  from screenshots.
- `Ctrl+Alt+K` — pause/resume, or reopen after access was closed.
- `Ctrl+Alt+Q` or the HUD close button — latch access closed+paused and hide the
  HUD/glow. The server stays connected.
- `Ctrl+Alt+M` or the HUD microphone button — toggle only microphone input.
  Only the user can unmute; never try to change the mute state yourself.
- `Ctrl+Alt+S` or the HUD stop-speech button — stop the current spoken reply.
- When an agent tool call hits closed access, the user sees a default-No
  Yes/No access dialog. Only the user's Yes reopens access.
- Call `control_status` (read-only) when you need to check `control`,
  `access_closed`, `hud_visible`, `microphone_muted`, `tts_rate`, or the current
  voice activity.

## Finishing desktop work

1. Call `release_control` when the desktop task is complete, or before ending a
   reply when no more desktop tools are needed. It latches access closed+paused,
   hides the HUD/glow/cursor, and frees the screen.
2. Keep control open only while the user explicitly wants an ongoing
   interactive or voice session; once they say stop/finish, release it.
3. Never reopen or resume control yourself; only the user can do that.
   Disconnecting the last MCP session also releases control automatically.

## Desktop workflow

- Call `update_hud(title=..., tasks=[...], active=<index>)` when starting a task,
  after each completed step, and with `clear=True` when finished. Keep task
  texts short (2–6 words) in the user's language.
- Prefer one `batch` call for repetitive sequences (up to 50 actions); verify
  with one screenshot afterwards. Prefer `screenshot(window=...)` or
  `region=...` over full-screen captures when possible.
- Prefer background routing (window messages / UI Automation). Real cursor
  movement is a brief fallback and restores the user's pointer/focus.
- For whole-page summaries do not rely on one viewport screenshot: read the full
  page text (browser/DOM snapshot, or select-all + copy and read the clipboard
  via `winframe_system`, or scroll and capture successive screens), then narrate
  with `voice_say(wait=False)` chunks so speech starts before all reading ends.
- Downloads, installs, and launching installers require user approval through
  `privileged_action`; never bypass the approval dialog.
- Stop if any tool reports `FAILSAFE`; the user hit the emergency stop.
- Keep spoken responses short when working by voice; never speak secrets,
  passwords, payment details, or 2FA codes.

## Live voice dialogue

Voice is local-only: Hex transcribes speech on-device and Windows SAPI speaks
on-device; temporary WAVs are deleted. MCP is pull-based — the server cannot
wake or ping the model. The agent receives speech only when it calls a voice
tool, so structure dialogue around one blocking turn per reply.

### Preferred tool: `voice_turn`

Use `voice_turn(say="...", timeout_seconds=15)` as the single call for one
conversational turn:

1. It first consumes and returns unconsumed user speech from the last 20 s
   (merging consecutive fragments into one `USER_SAID`) **without speaking
   `say`**. If the user interrupted while you were thinking, answer that
   interruption instead of talking over them.
2. If a live partial transcript shows the user is currently mid-utterance, it
   waits for that utterance's final transcript instead of speaking over them.
3. Otherwise it speaks `say` (omit or pass `""` to only listen), waits for the
   user's next complete utterance, and returns as soon as it ends. Speech
   captured during TTS, including barge-in, counts as fresh.
4. Natural pauses up to about 1.6 s stay inside one utterance
   (`WINFRAME_VOICE_SILENCE_SECONDS` overrides). The background listener also
   calibrates background noise and applies a soft spectral gate.

Dialogue timing rules:

- Use `timeout_seconds` of **8–15 s** (default 15, allowed 3–120) in live
  dialogue. Do **not** pass 30 s timeouts: if the user is silent, the call
  waits the full timeout before returning `NO_SPEECH`. The deadline is extended
  while a fresh live partial shows speech is active (including barge-in), with
  a short grace for the final transcript, so long utterances do not time out
  mid-sentence.
- If `NO_SPEECH` returns, ask once more or stop using voice.
- Check `TIMING: age_seconds=..., said_at=...` on every `USER_SAID`; large
  `age_seconds` means queued speech from earlier, not a reply to your last
  question.
- Keep spoken turns to 1–3 short sentences; ask one question at a time.
- Audio cannot be interrupted mid-call by the model; only the user can stop TTS
  via the HUD button, `Ctrl+Alt+S`, or barge-in.

### Outcomes from voice tools

- `USER_SAID: <transcript>\nTIMING: age_seconds=..., said_at=...` — user's
  speech; respond to it.
- `NO_SPEECH: ...` — user stayed silent for the timeout.
- `VOICE_INTERRUPTED: ...` — barge-in or manual stop; call `voice_turn`,
  `voice_inbox`, or `voice_listen` to read what the user said, then respond.
- `VOICE_ABORTED: ...` — user paused/closed access or hid the HUD; stop and
  wait for the user.
- `MIC_MUTED: ...` — microphone is muted with no recent/queued speech; do not
  retry listening or try to unmute. `voice_say` still works.
- `error: ...` — report the failure; check `voice_status` for setup details.

### Other voice tools

- `voice_inbox(timeout_seconds=0, consume=True)` — returns JSON
  `{"messages": [...], "live": {...} or null, "microphone_muted": bool}`.
  Use it between long desktop task steps, to peek without consuming, or to
  drain older entries. `live` is the partial transcript while the user is
  still speaking (computed from the last ~6 s of speech, `… ` prefix when
  truncated); it is non-consuming.
- `voice_listen(timeout_seconds=20, include_queued=False)` — waits only for a
  NEW utterance captured after the call starts. Use it when you explicitly do
  not want to speak; in dialogue prefer `voice_turn`.
- `voice_say(text, voice="", rate=None, wait=True)` — one-way TTS announcement
  through the active local backend (SAPI by default; optional Piper/Silero);
  works while the microphone is muted. With `wait=False` it validates the text
  and returns `QUEUED: <preview>` immediately: a singleton background worker
  plays queued chunks in order while you keep calling desktop/browser tools and
  enqueue more. Use this for streaming narration (enqueue an opening line, read
  the rest of a page, enqueue details). The queue clears on barge-in, manual
  stop, pause/close or HUD loss; `voice_status.speech_queue_pending` shows how
  many chunks are waiting. Blocking `voice_say` still returns `SPOKEN:` when
  playback finishes.
- `voice_ask(text, timeout_seconds=20)` — older speak-question-then-listen
  wrapper; prefer `voice_turn` for live dialogue.
- `voice_set_voice(backend, voice="")` — switch the persisted local TTS
  backend/voice for later speech calls without restarting: `sapi` (default,
  zero download), `piper` (lightweight neural; install `piper-dmitri` ~200 MB)
  or `silero` (neural; install `silero-baya`/`silero-xenia`). Silero requires
  user confirmation of its **CC BY-NC-SA 4.0 non-commercial** license and is
  never bundled in the repository. Install voices only when the user asks:
  `python scripts/install_voice.py --voice silero-baya --accept-license` or
  `--voice piper-dmitri` (files go to `%LOCALAPPDATA%\winframe\tts`; ~398 MB
  for Silero baya, ~200 MB for one Piper voice). `voice_status` shows active
  backend/voice and `tts_backends` availability, voices and licenses; missing
  backend files fall back to SAPI automatically.
- `voice_status()` — read-only setup diagnostics; works while paused/closed.

### Voice state rules

- Speech captured before the user presses microphone mute is still transcribed
  and queued; it remains readable through `voice_inbox`, `voice_listen`, and
  `voice_turn`'s recent-window check even while muted.
- Short speech heard while TTS plays is kept for 10 s as tentative speech and
  flushed if the user presses microphone mute in that window.
- The HUD «Медленнее»/«Быстрее» buttons set the user's persisted speech rate
  (-10..10). Omit `rate` to honor it; do not override unless the user asks for
  faster or slower speech.
- HUD voice line shows `Слушаю…` / `Слушаю: <partial>` while listening and
  `Говорю: …` while speaking; use `voice_inbox.live` if you need the current
  partial text while doing other work.
