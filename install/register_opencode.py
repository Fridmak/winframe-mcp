"""Merge windows_control + windows_mcp into the user's global OpenCode config."""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path


def default_config() -> Path:
    return Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".config" / "opencode" / "opencode.json"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=default_config())
    parser.add_argument("--python", required=True, help="venv python.exe for windows_control")
    parser.add_argument("--server", required=True, help="path to windows-control-mcp server.py")
    parser.add_argument("--windows-mcp-exe", required=True, help="path to windows-mcp.exe")
    parser.add_argument("--timeout-ms", type=int, default=60000)
    args = parser.parse_args()

    path = args.config
    data: dict = {}
    if path.exists():
        raw = path.read_text(encoding="utf-8-sig")
        if raw.strip():
            try:
                data = json.loads(raw)
            except ValueError as exc:
                raise SystemExit(f"existing config is not valid JSON, refusing to overwrite: {path}: {exc}")
        if not isinstance(data, dict):
            raise SystemExit(f"existing config root is not an object: {path}")

    mcp = data.setdefault("mcp", {})
    if not isinstance(mcp, dict):
        raise SystemExit("existing config key 'mcp' is not an object")
    servers = mcp.setdefault("servers", {})
    if not isinstance(servers, dict):
        raise SystemExit("existing config key 'mcp.servers' is not an object")

    servers["windows_control"] = {
        "type": "local",
        "command": [str(Path(args.python).resolve()), str(Path(args.server).resolve())],
        "environment": {"PYTHONUTF8": "1"},
        "timeout": {"startup": 71000, "catalog": args.timeout_ms, "execution": 600000},
    }
    servers["windows_mcp"] = {
        "type": "local",
        "command": [str(Path(args.windows_mcp_exe).resolve()), "serve"],
        "environment": {
            "ANONYMIZED_TELEMETRY": "false",
            "PYTHONUTF8": "1",
            "WINDOWS_MCP_SCREENSHOT_SCALE": "0.75",
        },
        "timeout": {"startup": 68000, "catalog": args.timeout_ms, "execution": 600000},
    }

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name("opencode.json.bak-mcp-install")
        if not backup.exists():
            backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    print(f"Registered windows_control and windows_mcp in {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
