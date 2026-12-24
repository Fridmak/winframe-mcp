import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import atomic_io


def test_atomic_io_writes_valid_json_and_cleans_temp(tmp_path):
    target = tmp_path / "nested" / "state.json"
    atomic_io.write_json(target, {"paused": True, "text": "Привет"})
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "paused": True, "text": "Привет"}
    assert [p.name for p in target.parent.iterdir()] == ["state.json"]
    atomic_io.write_json(target, {"paused": False})
    assert json.loads(target.read_text(encoding="utf-8")) == {"paused": False}
