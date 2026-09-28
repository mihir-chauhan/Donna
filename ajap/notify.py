"""A sound when a form is filled and waiting on you.

The `autofill` engine finishes in seconds and never submits, so every job it
touches ends with something for you to look at. Without an audible cue the whole
mode degrades into watching a queue, which defeats the point of a pass that runs
in background tabs while you do something else.

Deliberately fire-and-forget: a sound that fails is not a reason to fail an
application, so every error here is swallowed. Throttled, because a batch of 50
finishing back to back would otherwise be a burst of 50 chimes.
"""
from __future__ import annotations


import logging
import shutil
import subprocess
import threading
import time

log = logging.getLogger("ajap.notify")

SOUND_DIR = "/System/Library/Sounds"
DEFAULT_SOUND = "Glass"

# One chime per this many seconds at most. Long enough to collapse a fast batch
# into a single cue, short enough that two jobs you actually watched both sound.
MIN_INTERVAL_SECS = 3.0

_lock = threading.Lock()
_last_played = 0.0


def sound_path(name: str) -> str:
    return f"{SOUND_DIR}/{name or DEFAULT_SOUND}.aiff"


def ping(sound: str = DEFAULT_SOUND, force: bool = False) -> bool:
    """Play the alert. Returns whether it actually played.

    `force` bypasses the throttle, for the one-per-run "batch finished" cue that
    must not be swallowed just because a job chimed moments earlier.
    """
    global _last_played
    if not force:
        with _lock:
            now = time.monotonic()
            if now - _last_played < MIN_INTERVAL_SECS:
                return False
            _last_played = now
    else:
        with _lock:
            _last_played = time.monotonic()

    player = shutil.which("afplay")
    if not player:
        log.debug("no afplay on this platform; skipping the chime")
        return False
    try:
        # Detached: a 1-second sound must never hold up the next application.
        subprocess.Popen([player, sound_path(sound)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError as e:
        log.debug("could not play %s: %s", sound, e)
        return False


# ------------------------------------------------------------ channels
#
# How a "this needs you" message reaches the user, beyond the chime:
#   "imessage" -> Messages on this Mac (ajap/imessage.py), the default;
#   "email"    -> the SMTP mailer (ajap/mailer.py), only while email_enabled;
#   "off"      -> neither.
CHANNELS = ("imessage", "email", "off")
DEFAULT_CHANNEL = "imessage"


def channel(cfg) -> str:
    """The channel in use for this config: "imessage", "email" or ""."""
    name = str(getattr(cfg, "notify_channel", DEFAULT_CHANNEL)
               or DEFAULT_CHANNEL).strip().lower()
    if name == "email":
        return "email" if getattr(cfg, "email_enabled", False) else ""
    if name == "imessage":
        return "imessage"
    return ""


def channel_module(cfg):
    """The module that sends for this config (imessage or mailer), or None.
    Both expose send_recap / send_auth_request / send_digest / send_test."""
    which = channel(cfg)
    try:
        if which == "imessage":
            from . import imessage
            return imessage
        if which == "email":
            from . import mailer
            return mailer
    except ImportError:
        log.warning("the %s channel is unavailable", which)
    return None
