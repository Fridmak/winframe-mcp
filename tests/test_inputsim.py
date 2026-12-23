import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import inputsim


def test_vk_mapping_uses_us_physical_keys():
    assert inputsim.vk_for("ctrl") == 0x11
    assert inputsim.vk_for("z") == 0x5A  # would be -1 with a Russian layout in PyAutoGUI
    assert inputsim.vk_for("c") == 0x43
    assert inputsim.vk_for("a") == 0x41
    assert inputsim.vk_for("enter") == 0x0D
    assert inputsim.vk_for("f12") == 0x7B
    assert inputsim.vk_for("left") == 0x25
    assert inputsim.vk_for("not-a-key") is None


def test_keyboard_keys_cover_documented_names():
    for key in ("enter", "esc", "tab", "backspace", "delete", "f5", "win",
                "volumemute", "ctrl", "shift", "alt"):
        assert key in inputsim.KEYBOARD_KEYS
    assert inputsim._char_code("!") is not None
    assert inputsim._char_code("!")[0] & 1  # shift required on US layout
