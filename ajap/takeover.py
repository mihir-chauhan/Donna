"""Yield the mouse the moment the operator touches it.

An agent that fights you for the cursor is unusable — you nudge the mouse to
check something and it clicks anyway, on whatever is now under the pointer.

Telling human input from the agent's own is the whole problem. macOS's
`CGEventSourceSecondsSinceLastEventType` is no use: pyautogui posts its clicks to
the same HID event tap, so the agent's own actions keep resetting the "seconds
since last input" counter. Instead we track where the agent *left* the cursor
after each action; if the pointer is somewhere else and the agent hasn't moved
it, a human did. That is unambiguous, needs no extra permissions, and costs one
cheap poll every 200ms.
"""
from __future__ import annotations


import logging
import threading
import time

log = logging.getLogger("ajap.takeover")

DEFAULT_IDLE_SECONDS = 10.0
MOVE_THRESHOLD_PX = 12      # ignore sub-pixel jitter and trackpad noise
POLL_SECONDS = 0.2


class TakeoverMonitor:
    """Watches the cursor and holds `control.human` while the operator is active."""

    def __init__(self, control, idle_seconds: float = DEFAULT_IDLE_SECONDS,
                 threshold: int = MOVE_THRESHOLD_PX,
                 poll_seconds: float = POLL_SECONDS, pyautogui=None):
        self.control = control
        self.idle_seconds = idle_seconds
        self.threshold = threshold
        self.poll_seconds = poll_seconds
        self._g = pyautogui
        self._agent_pos = None       # where the agent last left the pointer
        self._acting = False         # an out-of-process agent is moving it now
        self._last_human = 0.0
        self._lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()
        self.on_change = None        # optional callback(bool active, float remaining)

    # ------------------------------------------------------------ agent side

    def note_agent_position(self, position=None):
        """Record where the agent just left the cursor. Call after every action."""
        try:
            pos = tuple(position or self._pyautogui().position())
        except Exception:
            return
        with self._lock:
            self._agent_pos = pos

    def agent_acting(self, phase: str, position=None):
        """An agent in another process (the Codex engine's MCP server) is about
        to move the pointer ("start") or has just finished ("end").

        Its moves never pass through note_agent_position in this process, so
        without this every click it made would read as the operator grabbing
        the mouse, and the run would pause itself after each action.
        """
        if phase == "start":
            with self._lock:
                self._acting = True
            return
        with self._lock:
            self._acting = False
        self.note_agent_position(position)

    def _pyautogui(self):
        if self._g is None:
            import pyautogui
            self._g = pyautogui
        return self._g

    # ------------------------------------------------------------- reporting

    @property
    def human_active(self) -> bool:
        return bool(getattr(self.control, "human", None)
                    and self.control.human.is_set())

    def seconds_until_resume(self) -> float:
        """How long until the agent takes back over; 0 when it already has."""
        if not self.human_active:
            return 0.0
        with self._lock:
            elapsed = time.time() - self._last_human
        return max(0.0, self.idle_seconds - elapsed)

    # --------------------------------------------------------------- polling

    def tick(self, now: float = None) -> bool:
        """One poll. Returns True while the operator is considered in control."""
        now = now or time.time()
        try:
            pos = tuple(self._pyautogui().position())
        except Exception:
            return self.human_active

        with self._lock:
            if self._acting:
                # Mid-action: wherever the pointer is, the agent put it there.
                self._agent_pos = pos
            agent_pos = self._agent_pos
            moved = agent_pos is not None and (
                abs(pos[0] - agent_pos[0]) > self.threshold
                or abs(pos[1] - agent_pos[1]) > self.threshold)
            if moved:
                self._last_human = now
                # The pointer is the human's now; treat this as the new baseline
                # so continuous movement keeps refreshing rather than re-firing.
                self._agent_pos = pos
            elapsed = now - self._last_human
            active = self._last_human > 0 and elapsed < self.idle_seconds

        human = getattr(self.control, "human", None)
        if human is not None:
            was = human.is_set()
            if active and not was:
                human.set()
                log.info("operator took the mouse — agent yielding")
                self._notify(True)
            elif not active and was:
                human.clear()
                log.info("operator idle for %.0fs — agent resuming", self.idle_seconds)
                self._notify(False)
        return active

    def _notify(self, active: bool):
        if self.on_change:
            try:
                self.on_change(active, self.seconds_until_resume())
            except Exception:
                log.debug("takeover callback failed", exc_info=True)

    def _run(self):
        while not self._stop.is_set():
            self.tick()
            self._stop.wait(self.poll_seconds)

    def start(self):
        if self._thread is not None:
            return
        self._stop.clear()
        self.note_agent_position()
        self._thread = threading.Thread(target=self._run, name="ajap-takeover",
                                        daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread = None
        human = getattr(self.control, "human", None)
        if human is not None:
            human.clear()
