# Installs WinFrame MCP + the pinned patched Windows-MCP and registers
# both MCP servers in the global OpenCode config. Windows 10/11, PowerShell 5.1+.
param(
    [switch]$SkipTests,
    [switch]$NoOpenCodeConfig,
    [switch]$NoReinstallSystemMcp
)
$ErrorActionPreference = "Stop"
$RepoRoot = (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $RepoRoot

function Find-Uv {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($candidate in @(
        (Join-Path $env:USERPROFILE ".local\bin\uv.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\uv\uv.exe")
    )) {
        if (Test-Path $candidate) { return $candidate }
    }
    throw "uv is required. Install it first: powershell -ExecutionPolicy Bypass -c `"irm https://astral.sh/uv/install.ps1 | iex`""
}

$Uv = Find-Uv
$VenvDir = Join-Path $RepoRoot ".venv"
$Py = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path $Py)) {
    Write-Host "[1/5] Creating Python 3.14 virtual environment..."
    & $Uv venv --python 3.14 $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "uv venv failed" }
} else {
    Write-Host "[1/5] Reusing existing virtual environment."
}

Write-Host "[2/5] Installing WinFrame MCP dependencies..."
& $Uv pip install --python $Py -r (Join-Path $RepoRoot "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "dependency installation failed" }
if (-not $SkipTests) {
    & $Uv pip install --python $Py -r (Join-Path $RepoRoot "requirements-dev.txt")
    if ($LASTEXITCODE -ne 0) { throw "test dependency installation failed" }
}

Write-Host "[3/5] Installing patched Windows-MCP 0.9.1..."
if (-not $NoReinstallSystemMcp) {
    & $Uv tool install --python 3.14 --force windows-mcp==0.9.1
    if ($LASTEXITCODE -ne 0) { throw "uv tool install windows-mcp==0.9.1 failed" }
}
$SitePackages = Join-Path $env:APPDATA "uv\tools\windows-mcp\Lib\site-packages"
& $Py (Join-Path $RepoRoot "install\apply_windows_mcp_patch.py") --site-packages $SitePackages
if ($LASTEXITCODE -ne 0) { throw "Windows-MCP patch failed" }

Write-Host "[4/5] Registering MCP servers and installing skill..."
if (-not $NoOpenCodeConfig) {
    $WmExe = Join-Path $env:APPDATA "uv\tools\windows-mcp\Scripts\windows-mcp.exe"
    & $Py (Join-Path $RepoRoot "install\register_opencode.py") `
        --python $Py --server (Join-Path $RepoRoot "server.py") --windows-mcp-exe $WmExe
    if ($LASTEXITCODE -ne 0) { throw "OpenCode registration failed" }
} else {
    Write-Host "Skipped OpenCode config (-NoOpenCodeConfig)."
}

if (-not $SkipTests) {
    Write-Host "[5/5] Running tests..."
    & $Py -m pytest -q (Join-Path $RepoRoot "tests")
    if ($LASTEXITCODE -ne 0) { throw "tests failed" }
} else {
    Write-Host "[5/5] Tests skipped (-SkipTests)."
}

Write-Host ""
Write-Host "Installed. Restart OpenCode to load the new MCP servers."
Write-Host "The panel is mandatory: desktop tools run only while the HUD is visible and active."
Write-Host "Hotkeys: Ctrl+Alt+K = pause/resume/reopen, Ctrl+Alt+Q = close access/hide HUD (server stays connected), Ctrl+Alt+M = mute/unmute microphone (voice only), Ctrl+Alt+S = stop current spoken reply."
Write-Host "After restart press Ctrl+Alt+K once if the panel says PAUSED."
$HexCmd = Get-Command hex -ErrorAction SilentlyContinue
if (-not $HexCmd) {
    $HexCandidate = Join-Path $env:APPDATA "hex\bin\hex.com"
    if (Test-Path $HexCandidate) { $HexCmd = Get-Item $HexCandidate }
}
if ($HexCmd) {
    $HexPath = $HexCmd.Source
    if (-not $HexPath) { $HexPath = $HexCmd.FullName }
    Write-Host "Voice: Hex detected at $HexPath; SAPI is default; optional Piper/Silero voices via scripts\install_voice.py (--voice silero-baya --accept-license)."
} else {
    Write-Host "Voice: Hex not found; voice_say still works with Windows SAPI. Install Hex from https://anoma.ly/hex/windows for voice_turn/voice_listen/voice_ask."
}
