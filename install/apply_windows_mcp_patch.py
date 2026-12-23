"""Patch the pinned Windows-MCP 0.9.1 install for this project.

- installs the mandatory HUD/paused gate into every Windows-MCP tool
- makes executable lookup resolve bare names via PATH (notepad, python, ...)
- rewrites Russian/English tool instructions to point GUI work at windows_control
- writes the Windows-MCP config that disables built-in desktop control and GUI tools

Safe to run more than once. Only targets Windows-MCP 0.9.1.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

EXPECTED_VERSION = "0.9.1"
HERE = Path(__file__).resolve().parent
PATCH_DIR = HERE / "windows_mcp_patches"

EN_INSTRUCTIONS = (
    "This server is used for Windows system tasks: PowerShell, FileSystem, Registry, "
    "Process, Clipboard, Notification, Scrape. All tools are disabled unless the "
    "windows_control status panel is visible and control is active; for screen, mouse, "
    "keyboard, window and application control use the windows_control MCP server "
    "(virtual AI cursor, background input, update_hud task panel). Do not use "
    "Windows-MCP tools for GUI work."
)
RU_INSTRUCTIONS = (
    "Этот сервер используется для системных задач Windows: PowerShell, FileSystem, "
    "Registry, Process, Clipboard, Notification, Scrape. Все инструменты отключены, "
    "пока не видна плашка windows_control и управление не активно; для управления "
    "экраном, мышью, клавиатурой, окнами и приложениями используйте MCP-сервер "
    "windows_control (виртуальный курсор AI, фоновый ввод, панель задач update_hud). "
    "Не используйте инструменты Windows-MCP для работы с GUI."
)

NEW_RESOLVE = '''def _resolve_executable(executable: str) -> Path:
    raw = Path(executable).expanduser()
    if raw.is_file():
        return raw.resolve()
    found = shutil.which(executable)
    if found:
        return Path(found).resolve()
    if not raw.suffix:
        found = shutil.which(executable + ".exe")
        if found:
            return Path(found).resolve()
    raise ValueError(f"Executable does not exist: {raw.resolve()}")
'''


def default_site_packages() -> Path:
    env = os.environ.get("WINDOWS_MCP_SITE")
    if env:
        return Path(env)
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "uv" / "tools" / "windows-mcp" / "Lib" / "site-packages"
    return Path.home() / "AppData" / "Roaming" / "uv" / "tools" / "windows-mcp" / "Lib" / "site-packages"


def check_version(site: Path) -> None:
    dist = site / f"windows_mcp-{EXPECTED_VERSION}.dist-info"
    if dist.is_dir():
        return
    found = sorted(p.name for p in site.glob("windows_mcp-*.dist-info"))
    raise SystemExit(
        f"Windows-MCP {EXPECTED_VERSION} is required; found {found or 'nothing'} in {site}. "
        f"Run: uv tool install --python 3.14 --force windows-mcp=={EXPECTED_VERSION}"
    )


def patch_app(pkg: Path) -> None:
    path = pkg / "tools" / "app.py"
    text = path.read_text(encoding="utf-8")
    if "import shutil" not in text:
        if "import json\n" not in text:
            raise SystemExit(f"unexpected app.py layout: {path}")
        text = text.replace("import json\n", "import json\nimport shutil\n", 1)
    if "def _resolve_executable(" not in text:
        raise SystemExit(f"unexpected app.py layout (missing _resolve_executable): {path}")
    pattern = re.compile(r"def _resolve_executable\(executable: str\) -> Path:.*?(?=\n\ndef _resolve_cwd\()",
                         re.DOTALL)
    if "shutil.which" not in text:
        text, n = pattern.subn(NEW_RESOLVE, text, count=1)
        if n != 1:
            raise SystemExit(f"could not patch _resolve_executable in {path}")
    path.write_text(text, encoding="utf-8")


def patch_tools_init(pkg: Path) -> None:
    path = pkg / "tools" / "__init__.py"
    text = path.read_text(encoding="utf-8")
    if "PanelGatedMCP" not in text:
        text = text.replace(
            "from windows_mcp.tools._panel_gate import PanelGatedMCP\n", "")
        marker = re.search(r"from windows_mcp\.tools import \((?:.|\n)*?\)\n", text)
        if not marker:
            raise SystemExit(f"unexpected tools/__init__.py layout: {path}")
        text = (text[:marker.end()]
                + "\nfrom windows_mcp.tools._panel_gate import PanelGatedMCP\n"
                + text[marker.end():])
        text = text.replace(
            "    for mod in _MODULES:\n"
            "        mod.register(mcp, get_desktop=get_desktop, get_analytics=get_analytics)",
            "    gated = PanelGatedMCP(mcp)\n"
            "    for mod in _MODULES:\n"
            "        mod.register(gated, get_desktop=get_desktop, get_analytics=get_analytics)",
        )
        if "gated = PanelGatedMCP(mcp)" not in text:
            raise SystemExit(f"could not patch register_all in {path}")
    path.write_text(text, encoding="utf-8")


def patch_language(pkg: Path) -> None:
    lang_dir = pkg / "language"
    if not lang_dir.is_dir():
        return
    for path in sorted(lang_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        text = RU_INSTRUCTIONS if path.stem.lower() == "ru" else EN_INSTRUCTIONS
        changed = False
        for variant in data.get("variants", []):
            if isinstance(variant, dict) and "instructions" in variant:
                if variant["instructions"] != text:
                    variant["instructions"] = text
                    changed = True
        if changed:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")


def install_config() -> Path:
    target = Path.home() / ".windows-mcp" / "config.toml"
    target.parent.mkdir(parents=True, exist_ok=True)
    source = PATCH_DIR / "windows_mcp_config.toml"
    content = source.read_text(encoding="utf-8")
    if target.exists():
        old = target.read_text(encoding="utf-8", errors="replace")
        if old == content:
            return target
        backup = target.with_name("config.toml.bak-mcp-install")
        if not backup.exists():
            backup.write_text(old, encoding="utf-8")
    target.write_text(content, encoding="utf-8")
    return target


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--site-packages", type=Path, default=default_site_packages())
    args = parser.parse_args()
    site = args.site_packages
    check_version(site)
    pkg = site / "windows_mcp"
    if not pkg.is_dir():
        raise SystemExit(f"windows_mcp package not found under {site}")
    plan = PATCH_DIR / "_panel_gate.py"
    if not plan.is_file():
        raise SystemExit(f"missing patch file {plan}")
    shutil.copy2(plan, pkg / "tools" / "_panel_gate.py")
    patch_app(pkg)
    patch_tools_init(pkg)
    patch_language(pkg)
    config = install_config()
    print(f"Patched Windows-MCP {EXPECTED_VERSION} in {pkg}")
    print(f"Windows-MCP config: {config}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
