"""Executes computer-tool actions with pyautogui.

Split out from the agent so tests can inject a fake executor and drive the whole
agent loop with no real mouse/keyboard/screen. Any executor just needs the
methods the agent calls plus `.screen`.
"""
from __future__ import annotations


import time

# Actions that change the world. The controller can require confirmation on
# these; the model's own Submit click is gated separately by mark_submitted.
MUTATING = {"left_click", "double_click", "triple_click", "right_click",
            "middle_click", "key", "type", "left_click_drag", "left_mouse_down"}

# Chords that macOS hands to the window server rather than the page. The model
# reaches for Windows/Linux conventions, and on a Mac several of those yank the
# operator out of the browser entirely: ctrl+arrow switches Spaces or opens
# Mission Control / App Expose, cmd+tab and cmd+` change app or window. One of
# these mid-application loses the Chrome window and strands the run.
_BLOCKED_CHORDS = {
    ("ctrl", "up"), ("ctrl", "down"), ("ctrl", "left"), ("ctrl", "right"),
    ("command", "tab"), ("command", "grave"), ("command", "space"),
    ("command", "q"), ("command", "h"), ("command", "m"), ("command", "w"),
    ("command", "option", "esc"), ("alt", "tab"), ("ctrl", "w"),
}
_BLOCKED_SINGLE = {"f3", "f4", "f11", "f12"}

# Editing shortcuts the model means literally; macOS just spells them with cmd.
_CTRL_TO_CMD = {"a", "c", "v", "x", "z", "f"}


def sanitize_combo(keys: list) -> tuple:
    """(keys_to_press, problem). `keys_to_press` is None when it must not fire."""
    lowered = [k.lower() for k in keys]
    key_set = tuple(sorted(lowered))

    if len(lowered) == 1 and lowered[0] in _BLOCKED_SINGLE:
        return None, (f"{'+'.join(keys)} is a macOS system key (Mission Control / "
                      f"Dashboard) and would leave the browser. Not sent.")

    for chord in _BLOCKED_CHORDS:
        if key_set == tuple(sorted(chord)):
            return None, (
                f"{'+'.join(keys)} is a macOS system shortcut — it switches "
                f"desktops, apps or windows instead of acting on the page, and "
                f"would strand this application. Not sent. Work inside the "
                f"current tab; on macOS use cmd (not ctrl) for editing "
                f"shortcuts, e.g. cmd+a to select a field's contents.")

    # ctrl+a on macOS moves the caret to the line start; the model means select-all.
    if len(lowered) == 2 and lowered[0] in ("ctrl", "control") \
            and lowered[1] in _CTRL_TO_CMD:
        return ["command", lowered[1]], None

    if len(lowered) == 2 and lowered[0] in ("ctrl", "control") \
            and lowered[1].isdigit():
        return None, (f"ctrl+{lowered[1]} switches browser tabs on Windows; on "
                      f"macOS it does nothing useful and tab-switching would "
                      f"leave the application. Not sent.")
    return keys, None


class PyAutoGuiExecutor:
    def __init__(self, screen, takeover=None):
        self.screen = screen
        self.takeover = takeover   # told where each action left the pointer
        import pyautogui
        self._g = pyautogui

    def run(self, action: str, inp: dict) -> str | None:
        """Perform an action. Return an error string, or None on success.

        Screenshots are taken by the agent after this returns, so we only need to
        settle the UI here.
        """
        g = self._g
        if action == "screenshot":
            pass
        elif action == "mouse_move":
            g.moveTo(*self.screen.to_native(*inp["coordinate"]))
        elif action in ("left_click", "right_click", "middle_click",
                        "double_click", "triple_click"):
            x, y = self.screen.to_native(*inp["coordinate"])
            button = {"right_click": "right", "middle_click": "middle"}.get(
                action, "left")
            clicks = {"double_click": 2, "triple_click": 3}.get(action, 1)
            g.click(x, y, clicks=clicks, button=button, interval=0.05)
        elif action == "left_click_drag":
            start = g.position()
            end = self.screen.to_native(*inp["coordinate"])
            g.moveTo(*start)
            g.dragTo(*end, duration=0.4, button="left")
        elif action == "type":
            g.typewrite(inp["text"], interval=0.02)
        elif action == "key":
            problems = []
            for combo in _normalize_keys(inp["text"]):
                safe, problem = sanitize_combo(combo)
                if problem:
                    problems.append(problem)
                    continue
                g.hotkey(*safe)
            if problems:
                return " ".join(problems)
        elif action == "scroll":
            if "coordinate" in inp:
                g.moveTo(*self.screen.to_native(*inp["coordinate"]))
            # pyautogui's scroll unit on macOS is a LINE, not a wheel notch, so
            # the old `* 100` sent 300+ lines and slammed the page to the top or
            # bottom -- losing the field that was just filled. A few lines per
            # requested unit keeps the previous section on screen.
            amount = _scroll_lines(inp.get("scroll_amount", 3))
            direction = inp.get("scroll_direction", "down")
            if direction in ("down", "right"):
                amount = -amount
            if direction in ("left", "right"):
                g.hscroll(amount)
            else:
                g.scroll(amount)
        elif action == "wait":
            time.sleep(min(float(inp.get("duration", 1)), 5))
        elif action in ("left_mouse_down", "left_mouse_up"):
            if "coordinate" in inp:
                g.moveTo(*self.screen.to_native(*inp["coordinate"]))
            (g.mouseDown if action == "left_mouse_down" else g.mouseUp)()
        elif action == "hold_key":
            key = inp["text"]
            g.keyDown(key)
            time.sleep(min(float(inp.get("duration", 1)), 5))
            g.keyUp(key)
        elif action in ("zoom", "cursor_position"):
            pass  # zoom is handled model-side; nothing to do locally
        else:
            return f"unsupported action: {action}"
        time.sleep(0.35)  # let the UI settle before the next screenshot
        # Baseline for takeover detection: anything that moves the pointer from
        # here on was the operator, not us.
        if self.takeover is not None:
            self.takeover.note_agent_position()
        return None


LINES_PER_SCROLL_UNIT = 3   # ~1/3 screen for the model's usual amount of 3-5
MAX_SCROLL_LINES = 30       # never more than about one screenful in one action


def _scroll_lines(amount) -> int:
    """Model's scroll_amount -> a bounded number of lines."""
    try:
        units = int(amount)
    except (TypeError, ValueError):
        units = 3
    units = max(1, units)
    return min(units * LINES_PER_SCROLL_UNIT, MAX_SCROLL_LINES)


def _normalize_keys(text: str) -> list[list[str]]:
    """'ctrl+a' -> [['ctrl','a']]; 'Return' -> [['enter']]."""
    aliases = {"return": "enter", "escape": "esc", "cmd": "command",
               "super": "command", "control": "ctrl", "delete": "del"}
    combos = []
    for chunk in text.split():
        keys = [aliases.get(k.lower(), k.lower()) for k in chunk.split("+")]
        combos.append(keys)
    return combos
