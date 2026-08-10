"""Screen capture + coordinate mapping for the computer-use agent.

The model reasons about a downscaled screenshot and returns coordinates in that
space. We map back to native pixels here. On a Retina Mac mss reports the full
2880x1800 framebuffer while pyautogui thinks the screen is 1440x900 — getting
this wrong sends every click to the wrong quadrant, the single most common bug
in these agents.

Multi-monitor: we capture ONE display, not the whole virtual desktop (stitching
two screens into a single 1400px-wide image makes the form text too small for
the model to read). Which display is chosen matters — if Chrome is on the
external monitor and we capture the built-in one, the agent is blind and every
click lands on the wrong screen. So we follow the browser window: `follow()`
re-picks the display that Chrome's window is actually on, and is called before
each application.

Import of pyautogui/mss is deferred so the rest of the app (and its tests) run
on machines without a display or those libraries installed.
"""
from __future__ import annotations


import base64
import io

MAX_EDGE = 1400


def window_rect(owner: str = "Google Chrome", min_width: int = 300):
    """Global-coordinate (left, top, width, height) of `owner`'s largest window.

    Uses the Quartz window list, which needs no permission beyond the Screen
    Recording grant the app already requires — unlike AppleScript window bounds,
    which additionally prompts for Apple Events control of Chrome.
    """
    try:
        import Quartz
        wins = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly
            | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID) or []
    except Exception:
        return None
    best = None
    for w in wins:
        if w.get("kCGWindowOwnerName") != owner:
            continue
        b = w.get("kCGWindowBounds") or {}
        rect = (int(b.get("X", 0)), int(b.get("Y", 0)),
                int(b.get("Width", 0)), int(b.get("Height", 0)))
        if rect[2] < min_width:
            continue
        if best is None or rect[2] * rect[3] > best[2] * best[3]:
            best = rect
    return best


def _overlap(rect, mon) -> int:
    """Area of intersection between a window rect and an mss monitor dict."""
    x, y, w, h = rect
    mx, my = mon["left"], mon["top"]
    mw, mh = mon["width"], mon["height"]
    dx = max(0, min(x + w, mx + mw) - max(x, mx))
    dy = max(0, min(y + h, my + mh) - max(y, my))
    return dx * dy


class Screen:
    def __init__(self, monitor: int | None = None):
        import mss  # noqa: local import — optional GUI dependency
        import pyautogui

        self._pyautogui = pyautogui
        pyautogui.FAILSAFE = True   # slam mouse to a corner to abort
        pyautogui.PAUSE = 0.1

        with mss.mss() as sct:
            # index 0 is the union of all displays; real displays start at 1.
            self.monitors = [dict(m) for m in sct.monitors]
        self.index = monitor or 1
        self._apply(self.index)

    # ------------------------------------------------------------------ setup

    def _apply(self, index: int):
        index = index if 0 < index < len(self.monitors) else 1
        mon = self.monitors[index]
        self.index = index
        self.origin = (mon["left"], mon["top"])
        self.native = (mon["width"], mon["height"])
        self.scale = min(1.0, MAX_EDGE / max(self.native))
        self.sent = (int(self.native[0] * self.scale),
                     int(self.native[1] * self.scale))

    def follow(self, owner: str = "Google Chrome") -> int:
        """Re-point at the display holding `owner`'s window. Returns the index."""
        if len(self.monitors) <= 2:  # single display: nothing to choose
            return self.index
        rect = window_rect(owner)
        if not rect:
            return self.index
        best, best_area = self.index, 0
        for i, mon in enumerate(self.monitors):
            if i == 0:
                continue
            area = _overlap(rect, mon)
            if area > best_area:
                best, best_area = i, area
        if best_area > 0 and best != self.index:
            self._apply(best)
        return self.index

    # ----------------------------------------------------------------- capture

    def to_native(self, x: int, y: int) -> tuple[int, int]:
        return (int(x / self.scale) + self.origin[0],
                int(y / self.scale) + self.origin[1])

    def grab(self) -> str:
        import mss
        from PIL import Image
        with mss.mss() as sct:
            raw = sct.grab(sct.monitors[self.index])
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        if img.size != self.sent:
            img = img.resize(self.sent, Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return base64.standard_b64encode(buf.getvalue()).decode()
