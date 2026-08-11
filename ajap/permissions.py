"""macOS permission preflight.

Screen Recording and Accessibility are granted separately, and the failure mode
when Accessibility is missing is silent: `CGEventPost` succeeds, no exception is
raised, and the click simply never reaches the target app. The agent then spends
its whole turn budget clicking a page that never responds and parks the job as
needs_review — which is what makes this worth checking up front rather than
discovering it 20 API calls later.
"""
from __future__ import annotations


import sys
import time

_AS = ("/System/Library/Frameworks/ApplicationServices.framework"
       "/ApplicationServices")

GRANT_HINT = (
    "System Settings > Privacy & Security > Accessibility, then enable the app "
    "you launched AJAP from (Terminal, iTerm, VS Code...) and restart it."
)


def accessibility_trusted() -> bool | None:
    """True/False on macOS, None where the question doesn't apply."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        lib = ctypes.cdll.LoadLibrary(_AS)
        lib.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(lib.AXIsProcessTrusted())
    except Exception:
        return None


def input_works(pyautogui=None) -> bool:
    """Move the cursor a few pixels and check it actually moved.

    The authoritative test: it catches a missing grant, a stale grant that needs
    an app restart, and anything else that eats synthetic events.
    """
    try:
        if pyautogui is None:
            import pyautogui
        x, y = pyautogui.position()
        w, h = pyautogui.size()
        # Stay well clear of the screen corners so we never trip the failsafe.
        target = (min(max(x + 8, 40), w - 40), min(max(y + 8, 40), h - 40))
        if target == (x, y):
            target = (target[0] - 8, target[1])
        prior_failsafe = pyautogui.FAILSAFE
        pyautogui.FAILSAFE = False
        try:
            pyautogui.moveTo(*target)
            time.sleep(0.15)
            moved = tuple(pyautogui.position()) == target
            pyautogui.moveTo(x, y)  # put it back
        finally:
            pyautogui.FAILSAFE = prior_failsafe
        return moved
    except Exception:
        return False


def check_executor(executor) -> str | None:
    """Return a human-readable problem for a real-input executor, else None.

    Fake executors used by the tests and the e2e harness are left alone.
    """
    if not hasattr(executor, "_g"):  # not the pyautogui executor
        return None
    if input_works(executor._g):
        return None
    trusted = accessibility_trusted()
    detail = ("Accessibility permission is not granted."
              if trusted is False else
              "synthetic mouse/keyboard events are not reaching the system.")
    return (f"Input is blocked: {detail} Clicks and keystrokes would be "
            f"silently dropped, so nothing could be filled in. Fix: {GRANT_HINT}")
