"""Yielding the mouse to the operator.

The detection has to distinguish the agent's own cursor moves from a human's,
which rules out macOS's "seconds since last input" clock — pyautogui posts to
the same event tap, so the agent keeps resetting it. These tests pin the
position-baseline approach that replaces it.
"""
import time

from ajap.controller import Control
from ajap.takeover import TakeoverMonitor


class FakeMouse:
    def __init__(self, pos=(500, 500)):
        self._pos = pos

    def position(self):
        return self._pos

    def move_to(self, x, y):
        self._pos = (x, y)


def _monitor(mouse, idle=10.0):
    control = Control()
    m = TakeoverMonitor(control, idle_seconds=idle, pyautogui=mouse)
    m.note_agent_position()
    return control, m


def test_agent_moving_its_own_cursor_is_not_a_takeover():
    mouse = FakeMouse()
    control, m = _monitor(mouse)
    mouse.move_to(900, 700)       # the agent moved it...
    m.note_agent_position()       # ...and said so
    assert m.tick() is False
    assert not control.human.is_set()


def test_a_human_nudge_yields_immediately():
    mouse = FakeMouse()
    control, m = _monitor(mouse)
    mouse.move_to(520, 640)       # moved without the agent claiming it
    assert m.tick() is True
    assert control.human.is_set()


def test_tiny_jitter_is_ignored():
    """Trackpad noise must not stall the agent."""
    mouse = FakeMouse((500, 500))
    control, m = _monitor(mouse)
    mouse.move_to(505, 503)
    assert m.tick() is False
    assert not control.human.is_set()


def test_control_returns_after_the_idle_window():
    mouse = FakeMouse()
    control, m = _monitor(mouse, idle=10.0)
    mouse.move_to(800, 800)
    now = time.time()
    m.tick(now=now)
    assert control.human.is_set()

    m.tick(now=now + 9.0)
    assert control.human.is_set(), "still the operator's at 9s"
    m.tick(now=now + 10.5)
    assert not control.human.is_set(), "agent takes over after the idle window"


def test_continued_movement_keeps_pushing_the_deadline_out():
    mouse = FakeMouse()
    control, m = _monitor(mouse, idle=10.0)
    now = time.time()
    mouse.move_to(800, 800); m.tick(now=now)
    mouse.move_to(820, 830); m.tick(now=now + 8)
    m.tick(now=now + 15)
    assert control.human.is_set(), "8s-mark movement reset the clock"
    m.tick(now=now + 19)
    assert not control.human.is_set()


def test_seconds_until_resume_counts_down():
    mouse = FakeMouse()
    control, m = _monitor(mouse, idle=10.0)
    mouse.move_to(800, 800)
    m.tick()
    remaining = m.seconds_until_resume()
    assert 9.0 < remaining <= 10.0
    control.human.clear()
    assert m.seconds_until_resume() == 0.0


def test_stopping_hands_control_back():
    mouse = FakeMouse()
    control, m = _monitor(mouse)
    mouse.move_to(800, 800); m.tick()
    assert control.human.is_set()
    m.stop()
    assert not control.human.is_set(), "a stopped monitor must not wedge the agent"


def test_a_broken_mouse_never_wedges_the_agent():
    class Broken:
        def position(self):
            raise RuntimeError("no display")

    control = Control()
    m = TakeoverMonitor(control, pyautogui=Broken())
    m.note_agent_position()
    assert m.tick() is False
    assert not control.human.is_set()


# ------------------------------------------------------- agent integration

def test_agent_waits_while_the_operator_has_the_mouse(store, cfg):
    from ajap.agent import ApplicationAgent
    from ajap.fakes import FakeExecutor
    control = Control()
    a = ApplicationAgent(None, FakeExecutor(), store, cfg, control=control)
    assert a._human_has_the_mouse() is False
    control.human.set()
    assert a._human_has_the_mouse() is True


def test_stop_still_wins_over_a_takeover(store, cfg):
    """Stop must not be swallowed by an operator-yield wait."""
    from ajap.agent import ApplicationAgent
    from ajap.fakes import FakeExecutor
    control = Control()
    control.human.set()
    control.stopped.set()
    a = ApplicationAgent(None, FakeExecutor(), store, cfg, control=control)
    a._wait_if_paused()          # returns rather than hanging
