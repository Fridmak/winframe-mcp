# Architecture

## Components

- `server.py` — MCP server `winframe` (26 tools). Loads lazily
  `uiautomation`, `mss`, and runs OpenCV/NumPy template matching in a
  short-lived subprocess (`find_on_screen`). All tools except `control_status`
  are wrapped by `_guard`: paused check, HUD-visible gate, fail-safe corner
  check, error normalization and activity heartbeat.
- `bginput.py` — background routes: UI Automation patterns, posted window
  messages, and a `borrow` fallback that temporarily uses the real input and
  restores the user's cursor/focus.
- `inputsim.py` — lightweight real input (mouse/Wheel/drag, US virtual-key
  mapping for hotkeys, Unicode `SendInput` text, silent window activation via
  `AttachThreadInput`/`SwitchToThisWindow`). Replaces PyAutoGUI.
- `overlay.py` — Win32 layered windows rendered with Pillow (3–4x
  supersampling): per-monitor edge glow, compact task/status HUD with
  Pause/Resume and Close-access buttons, virtual `AI` cursor. Always visible
  while the server runs; excluded from screen capture.
- `killswitch.py` — shared `control-state.json` (`paused`, `closed`),
  `Ctrl+Alt+K` toggle/reopen, `Ctrl+Alt+Q` close, tray icon; the process stays
  connected when access is closed.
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
- `tray-active.ico`, `tray-paused.ico`.
- `close.request` — transient marker from HUD Close button to killswitch.

`actions.log` in the install directory is rotated by `RotatingFileHandler`
(256 KB, 2 backups). Stale HUD/activity/request/tmp files are removed on server
start.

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
   `hud.json`/`activity.json`, and check HUD visibility by class name. If the
   owner exits, a watchdog promotes another server process within ~2 s.
   HUD dragging polls the mouse button instead of `SetCapture`, so user drags
   cannot capture the agent's synthetic mouse input.
