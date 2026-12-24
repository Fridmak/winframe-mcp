"""Atomic JSON writes shared by WinFrame state files.

Each writer uses a process/thread-unique temporary file so concurrent server
processes cannot interleave writes to the same ``*.tmp`` path.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path


def write_json(path: Path | str, data, *, ensure_ascii: bool = False) -> None:
    """Serialize data as JSON and atomically replace path, creating parents."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(
        f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=ensure_ascii), encoding="utf-8")
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
