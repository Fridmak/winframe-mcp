"""Safety policy: block downloads/installs and protect critical processes.

Pure functions only so the policy is unit-testable without touching the desktop.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Command fragments that download or install software. Matched case-insensitively
# against anything Claude would launch or type, because typing "winget install x"
# into a terminal is the same act as launching it.
_INSTALL_DOWNLOAD_PATTERNS: list[tuple[str, str]] = [
    (r"\bwinget\s+(install|upgrade|import)\b", "winget install/upgrade"),
    (r"\bchoco(latey)?\s+(install|upgrade)\b", "Chocolatey install"),
    (r"\bscoop\s+(install|update)\b", "Scoop install"),
    (r"\b(pip3?|python\s+-m\s+pip|uv\s+pip|pipx)\s+install\b", "pip install"),
    (r"\b(npm|pnpm|yarn|bun)\s+(i|install|add)\b", "Node package install"),
    (r"\bnpx\s", "npx (downloads and runs packages)"),
    (r"\bcargo\s+install\b", "cargo install"),
    (r"\bgo\s+install\b", "go install"),
    (r"\bgem\s+install\b", "gem install"),
    (r"\bdotnet\s+tool\s+install\b", "dotnet tool install"),
    (r"\bmsiexec\b", "MSI installer"),
    (r"\b(add|install)-appxpackage\b", "AppX install"),
    (r"\binstall-(module|package|script)\b", "PowerShell module install"),
    (r"\b(invoke-webrequest|iwr|invoke-restmethod|irm|start-bitstransfer)\b", "PowerShell web download"),
    (r"\b(curl|wget)(\.exe)?\b", "curl/wget download"),
    (r"\bbitsadmin\b", "BITS download"),
    (r"\bcertutil\b.*-urlcache", "certutil download"),
    (r"\bgit\s+clone\b", "git clone"),
    (r"\bnet\.webclient\b|downloadfile|downloadstring", ".NET web download"),
    (r"\bdism\b.*(/add-package|/enable-feature)", "DISM package install"),
    (r"\benable-windowsoptionalfeature\b", "Windows feature install"),
]

# Files whose mere opening starts an installer.
_INSTALLER_FILE = re.compile(
    r"(\.(msi|msix|msixbundle|appx|appxbundle|msp)$)"
    r"|((^|[\\/])[^\\/]*(setup|install|installer|update|updater)[^\\/]*\.exe$)",
    re.IGNORECASE,
)

# URLs pointing straight at a downloadable payload.
_DOWNLOAD_URL = re.compile(
    r"^\s*(https?|ftp)://\S+\.(exe|msi|msix|appx|zip|7z|rar|tar|gz|tgz|iso|img|dmg|"
    r"apk|jar|bat|cmd|ps1|vbs|scr|dll)(\?\S*)?\s*$",
    re.IGNORECASE,
)

# Store pages are installs-by-click; block the deep links that open them.
_STORE_URI = re.compile(r"^\s*(ms-windows-store|ms-appinstaller):", re.IGNORECASE)

# Killing these logs the user out, blue-screens, or kills Claude itself.
PROTECTED_PROCESSES = frozenset(
    {
        "system", "registry", "idle", "smss.exe", "csrss.exe", "wininit.exe",
        "winlogon.exe", "services.exe", "lsass.exe", "lsaiso.exe", "svchost.exe",
        "dwm.exe", "explorer.exe", "fontdrvhost.exe", "sihost.exe", "ctfmon.exe",
        "audiodg.exe", "spoolsv.exe", "msmpeng.exe", "securityhealthservice.exe",
        "conhost.exe", "openconsole.exe", "claude.exe", "taskmgr.exe", "memcompression",
    }
)

# Runtimes that often host Claude or other important apps by name. Killing ALL
# processes with one of these names is still refused, but closing one specific
# window/PID the agent targets (e.g. its own Tk test window) is allowed unless
# the PID is in the actual protected ancestor set.
HOST_PROCESS_NAMES = frozenset(
    {"node.exe", "python.exe", "pythonw.exe", "windowsterminal.exe"}
)


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str = ""


ALLOW = Verdict(True)


def check_command(text: str) -> Verdict:
    """Decide whether launching/typing `text` would download or install software."""
    if not text:
        return ALLOW
    stripped = text.strip().strip('"')
    if _STORE_URI.search(stripped):
        return Verdict(False, "opens the Microsoft Store / App Installer")
    if _DOWNLOAD_URL.search(stripped):
        return Verdict(False, "URL points directly at a downloadable file")
    if _INSTALLER_FILE.search(stripped):
        return Verdict(False, "file is an installer package")
    for pattern, label in _INSTALL_DOWNLOAD_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            return Verdict(False, f"looks like a download/install command ({label})")
    return ALLOW


def check_process_kill(name: str, pid: int, protected_pids: set[int],
                       *, specific_pid: bool = False) -> Verdict:
    """Decide whether a process may be closed.

    specific_pid=True means the caller resolved one concrete window/PID (not a
    bare process name that could kill every python/node/terminal instance).
    """
    if pid in protected_pids:
        return Verdict(False, "this process hosts Claude itself")
    lname = name.lower()
    if lname in PROTECTED_PROCESSES:
        return Verdict(False, f"{name} is a protected system/host process")
    if lname in HOST_PROCESS_NAMES and not specific_pid:
        return Verdict(False, f"{name} can host Claude or other apps; target a specific window/PID instead")
    return ALLOW


def denial_message(action: str, verdict: Verdict) -> str:
    return (
        f"BLOCKED: {action} — {verdict.reason}.\n"
        "Downloads and installs need the user's explicit permission. Ask the user; "
        "if they approve, call `privileged_action` with the exact command. That tool "
        "is gated by a Claude Code permission prompt the user must click themselves."
    )
