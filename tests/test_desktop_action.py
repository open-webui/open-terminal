import asyncio

import pytest

from open_terminal.desktop.router import Desktop, perform_action


class Body:
    action = "click"
    button = "left"
    x = 100
    y = 200


class FakeDesktop:
    """Mimics xdotool: `mousemove --sync` hangs if the pointer does not move."""

    def __init__(self, pointer):
        self.pointer = pointer
        self.calls = []

    async def run(self, *command, **kwargs):
        self.calls.append(command)
        if command[1] == "getmouselocation":
            x, y = self.pointer
            return f"X={x}\nY={y}\nSCREEN=0\nWINDOW=1\n".encode()
        if "mousemove" in command:
            target = (int(command[-2]), int(command[-1]))
            if target == self.pointer:
                raise RuntimeError("timed out")
            self.pointer = target
        return b""


def test_click_at_current_pointer_position_skips_move():
    desktop = FakeDesktop((100, 200))
    asyncio.run(perform_action(desktop, Body()))
    assert not any(call[1] == "mousemove" for call in desktop.calls)
    assert any(call[1] == "click" for call in desktop.calls)


def test_click_elsewhere_still_moves_first():
    desktop = FakeDesktop((5, 5))
    asyncio.run(perform_action(desktop, Body()))
    assert [call[1] for call in desktop.calls if call[1] != "getmouselocation"] == [
        "mousemove",
        "click",
    ]


def test_zero_length_drag_skips_mousemove():
    class Drag(Body):
        action = "drag"
        to_x = 100
        to_y = 200

    desktop = FakeDesktop((100, 200))
    asyncio.run(perform_action(desktop, Drag()))
    assert not any("mousemove" in call for call in desktop.calls)
    assert any(call[1] == "mousedown" for call in desktop.calls)
    assert any(call[1] == "mouseup" for call in desktop.calls)


def test_drag_elsewhere_still_moves():
    class Drag(Body):
        action = "drag"
        to_x = 300
        to_y = 400

    desktop = FakeDesktop((100, 200))
    asyncio.run(perform_action(desktop, Drag()))
    assert any("mousemove" in call for call in desktop.calls)
    assert desktop.pointer == (300, 400)


def test_timeout_error_has_message():
    class Slow(Desktop):
        def __init__(self):
            self.fs = type("FS", (), {"username": None})()

        async def spawn(self, *command, **kwargs):
            return await asyncio.create_subprocess_exec(
                "sleep", "5", stdout=asyncio.subprocess.PIPE
            )

    with pytest.raises(RuntimeError, match="timed out"):
        asyncio.run(Slow().run("sleep", "5", timeout=0.2))
