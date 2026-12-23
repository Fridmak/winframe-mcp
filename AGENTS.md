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
     Yes/No dialog for permission);
   - press `Ctrl+Alt+K` if the panel shows ПАУЗА.

## Runtime rules for agents using the MCP

- Every `windows_control` and `windows_mcp` tool refuses while the HUD is not
  visible or control is paused. Do not try to work around that via shell.
- Prefer `batch` for repetitive UI sequences and one verification screenshot
  afterwards; prefer `screenshot(window=...)` / `region=...` for checks.
- Do not resume control yourself; only the user presses `Ctrl+Alt+K` / the
  HUD button.

## Development

- `pytest` must stay green; tests live in `tests/`.
- Windows-MCP patches are version-pinned to 0.9.1 in
  `install/apply_windows_mcp_patch.py`; keep idempotency.
