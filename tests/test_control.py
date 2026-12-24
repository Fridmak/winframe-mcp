import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

import routing
from control_state import ControlState


# ---------------------------------------------------------------- message packing
@pytest.mark.parametrize("x,y,expected", [
    (0, 0, 0),
    (10, 20, (20 << 16) | 10),
    (-5, 7, (7 << 16) | 0xFFFB),          # negative client coords are signed 16-bit
    (1919, -1, (0xFFFF << 16) | 1919),
])
def test_make_lparam(x, y, expected):
    assert routing.make_lparam(x, y) == expected


def test_wheel_wparam_up_and_down():
    assert routing.wheel_wparam(120) == 120 << 16
    assert routing.wheel_wparam(-240) == (0x10000 - 240) << 16


def test_key_lparam_down_and_up():
    down = routing.key_lparam(0x1C)
    up = routing.key_lparam(0x1C, up=True)
    assert down == 1 | (0x1C << 16)
    assert up == 1 | (0x1C << 16) | (1 << 30) | (1 << 31)
    assert routing.key_lparam(0x4B, extended=True) & (1 << 24)


def test_button_messages_single_left():
    assert routing.button_messages("left", 1) == [
        ("WM_LBUTTONDOWN", "MK_LBUTTON"), ("WM_LBUTTONUP", 0)]


def test_button_messages_double_right():
    assert routing.button_messages("right", 2) == [
        ("WM_RBUTTONDOWN", "MK_RBUTTON"), ("WM_RBUTTONUP", 0),
        ("WM_RBUTTONDBLCLK", "MK_RBUTTON"), ("WM_RBUTTONUP", 0)]


# -------------------------------------------------------------------- routing
def test_real_mode_only_borrows():
    assert routing.click_routes("real", "left", 1) == ["borrow"]


def test_auto_left_single_click_tries_uia_then_message_then_borrow():
    assert routing.click_routes("auto", "left", 1) == ["uia", "message", "borrow"]


def test_background_mode_never_borrows():
    assert "borrow" not in routing.click_routes("background", "left", 1)


@pytest.mark.parametrize("button,clicks", [("right", 1), ("left", 2), ("middle", 1)])
def test_uia_only_for_plain_left_click(button, clicks):
    assert routing.click_routes("auto", button, clicks) == ["message", "borrow"]


def test_unknown_mode_rejected():
    with pytest.raises(ValueError):
        routing.click_routes("sideways", "left", 1)


def test_keyboard_routes():
    assert routing.key_routes("auto") == ["message", "borrow"]
    assert routing.key_routes("background") == ["message"]
    assert routing.key_routes("real") == ["borrow"]


def test_chromium_typing_uses_uia_value_not_messages():
    # Chromium drops keyboard messages posted to a background window.
    assert routing.key_routes("auto", chromium=True) == ["uia_value", "borrow"]
    assert routing.key_routes("background", chromium=True) == ["uia_value"]
    assert routing.key_routes("real", chromium=True) == ["borrow"]


def test_chromium_key_presses_borrow():
    # A value-setter cannot press Enter/arrows, so keys in Chromium borrow.
    assert routing.key_routes("auto", chromium=True, text=False) == ["borrow"]
    assert routing.key_routes("background", chromium=True, text=False) == []


@pytest.mark.parametrize("cls,expected", [
    ("Chrome_WidgetWin_1", True), ("Chrome_WidgetWin_0", True),
    ("Chrome_RenderWidgetHostHWND", True), ("Notepad", False), ("Edit", False)])
def test_is_chromium(cls, expected):
    assert routing.is_chromium(cls) is expected


# ----------------------------------------------------------------- kill switch
def test_state_defaults_to_active(tmp_path):
    assert ControlState(tmp_path / "state.json").is_paused() is False


def test_toggle_and_persist(tmp_path):
    path = tmp_path / "state.json"
    s = ControlState(path)
    assert s.toggle() is True
    assert s.is_paused() is True
    # A second instance (another server process) sees the same state.
    assert ControlState(path).is_paused() is True
    assert s.toggle() is False
    assert ControlState(path).is_paused() is False


def test_corrupt_state_file_fails_safe_to_paused(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    assert ControlState(path).is_paused() is True


@pytest.fixture
def server_with_state(tmp_path, monkeypatch):
    import control_state as ks
    import server
    state = ControlState(tmp_path / "state.json")
    monkeypatch.setattr(ks, "STATE", state)
    # Keep the corner failsafe out of the way regardless of where the real cursor is.
    monkeypatch.setattr(server.win32api, "GetCursorPos", lambda: (500, 500))
    return server, state


def test_guard_runs_tool_when_active(server_with_state):
    server, _ = server_with_state
    assert server._guard(lambda: "ran")() == "ran"


def test_guard_refuses_every_tool_when_paused(server_with_state):
    server, state = server_with_state
    state.set_paused(True)
    calls = []
    assert server._guard(lambda: calls.append(1))() == server.PAUSED_MSG
    assert server._guard(lambda: ["img"], as_list=True)() == [server.PAUSED_MSG]
    assert calls == []


def test_guard_refuses_in_failsafe_corner(server_with_state, monkeypatch):
    server, _ = server_with_state
    monkeypatch.setattr(server.win32api, "GetCursorPos", lambda: (0, 0))
    assert server._guard(lambda: "ran")() == server.FAILSAFE_MSG


def test_state_change_seen_after_external_write(tmp_path):
    path = tmp_path / "state.json"
    a, b = ControlState(path), ControlState(path)
    assert a.is_paused() is False
    b.set_paused(True)
    assert a.is_paused() is True
def test_guard_catches_unexpected_exceptions(server_with_state, monkeypatch):
    server, _ = server_with_state
    monkeypatch.setattr(server, "_touch_activity", lambda: None)
    def boom():
        raise RuntimeError("boom")
    assert server._guard(boom)() == "error: RuntimeError: boom"
    assert server._guard(boom, as_list=True)() == ["error: RuntimeError: boom"]


def test_guard_requires_visible_hud_when_main_started(server_with_state, monkeypatch):
    server, _ = server_with_state
    monkeypatch.setattr(server, "_MAIN_STARTED", True)
    monkeypatch.setattr(server, "_touch_activity", lambda: None)
    monkeypatch.setattr(server, "_wait_hud_visible", lambda timeout=1.5: False)
    calls = []
    assert server._guard(lambda: calls.append(1))() == server.HUD_LOCKED_MSG
    assert server._guard(lambda: calls.append(1), as_list=True)() == [server.HUD_LOCKED_MSG]
    assert calls == []
    monkeypatch.setattr(server, "_wait_hud_visible", lambda timeout=1.5: True)
    assert server._guard(lambda: "ran")() == "ran"


def test_batch_runs_actions_and_stops_on_error(server_with_state, monkeypatch):
    server, _ = server_with_state
    monkeypatch.setattr(server, "_touch_activity", lambda: None)
    calls = []

    def fake_pixel_color(x=None, y=None):
        calls.append((x, y))
        return "error: bad pixel" if x == 0 else "ok"

    monkeypatch.setattr(server, "pixel_color", fake_pixel_color)
    out = server.batch([{"tool": "pixel_color", "x": 1, "y": 2},
                        {"tool": "pixel_color", "x": 3, "y": 4}])
    assert "2 requested, 2 ok" in out
    assert calls == [(1, 2), (3, 4)]

    calls.clear()
    stopped = server.batch([{"tool": "pixel_color", "x": 0, "y": 0},
                            {"tool": "pixel_color", "x": 5, "y": 6}])
    assert "1 requested" not in stopped and "2 requested, 0 ok" in stopped
    assert "stopped on error" in stopped
    assert calls == [(0, 0)]

    calls.clear()
    continued = server.batch([{"tool": "pixel_color", "x": 0, "y": 0},
                              {"tool": "pixel_color", "x": 7, "y": 8}],
                             stop_on_error=False)
    assert "2 requested, 1 ok" in continued
    assert calls == [(0, 0), (7, 8)]

    bad = server.batch([{"tool": "close_program", "target": "x"}])
    assert "not allowed" in bad and "0 ok" in bad
    assert server.batch([{"tool": "pixel_color"}] * 51).startswith("error:")


def test_encode_native_and_scaled_notes(server_with_state):
    server, _ = server_with_state
    img = server.PILImage.new("RGB", (120, 60), "white")
    _, note = server._encode(img, 10, 20, 0)
    assert "120x60" in note and "1 image px = 1 screen px" in note
    _, note2 = server._encode(server.PILImage.new("RGB", (120, 60), "white"), 0, 0, 60)
    assert "1 image px = 2.000 screen px" in note2

def test_closed_state_latches_and_reopens(tmp_path):
    path = tmp_path / "state.json"
    s = ControlState(path)
    s.close_access()
    assert s.is_paused() is True
    assert s.is_closed() is True
    assert ControlState(path).is_closed() is True
    # Ctrl+Alt+K / tray click on a closed state reopens active.
    assert s.toggle() is False
    assert s.is_paused() is False
    assert s.is_closed() is False
    s.close_access()
    s.reopen()
    assert s.is_paused() is False and s.is_closed() is False
    # A normal pause does not set closed; set_paused clears closed.
    s.set_paused(True)
    assert s.is_paused() is True and s.is_closed() is False


def test_guard_requests_access_when_closed(server_with_state, monkeypatch):
    server, state = server_with_state
    monkeypatch.setattr(server, "_MAIN_STARTED", True)
    monkeypatch.setattr(server, "_touch_activity", lambda: None)
    monkeypatch.setattr(server, "_wait_hud_visible", lambda timeout=1.5: True)
    state.close_access()
    requests = []

    def deny(tool):
        requests.append(tool)
        return False

    monkeypatch.setattr(server, "_request_access", deny)
    calls = []
    assert server._guard(lambda: calls.append(1))() == server.ACCESS_DENIED_MSG
    assert calls == [] and requests == ["<lambda>"]

    def approve(tool):
        requests.append(tool)
        state.reopen()
        return True

    monkeypatch.setattr(server, "_request_access", approve)
    assert server._guard(lambda: "ran")() == "ran"
    assert requests[-1] == "<lambda>"
