"""Keeps FaceTime calls possible on a Mac nobody is sitting at.

Oct 1: every call Donna placed died, and nothing in her own log said why.
Three separate things, each handled here:

  - A macOS permission pop-up nobody was there to click ("Google Chrome"
    would like to access the microphone). While one waits, coreaudiod
    starts no audio stream for anyone, so the phone rings, the pickup
    "connects", FaceTime's audio start times out and the call fails ~20 s
    later. audio_stuck() opens a stream to see; dismiss_mic_prompt() presses
    "Don't Allow" on another app's prompt (never Donna's own). Audio that
    stays stuck gets a text, and calls are still placed: a ring that drops
    on pickup still wakes someone. Slow is not stuck: at 2:47pm that day a
    stream took 14 s to start on an overloaded Mac and the text went out
    over nothing. So a first miss is only looked at again a minute later,
    with AUDIO_SLOW to start in, and the text waits for that second miss.
  - The shut lid. Without an external display macOS drops the Mac into dark
    wake ~10 s after every wake, whatever caffeinate asserts, and Donna
    herself only runs in bursts there. hold_lid_awake() breaks that cycle
    (no admin rights needed), before a call and all the time, but only
    while the Mac is on its charger: on battery a shut lid is left to sleep.
  - A ring left "in flight" for an escalation that ended while its call was
    still being set up: the escalator then never dialed again. unstick()
    clears it.

tick(daemon) runs on each pass of the donna-calls thread; ready() runs right
before a call is dialed. This module is new, so a hot deploy loads it without
a restart.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import logging
import re
import subprocess
import sys
import time

from . import facetime

log = logging.getLogger("donna.callguard")

LID_EVERY = 5.0               # tick: look at the lid this often
LID_BACKOFF_MAX = 300.0       # ... backing off to this while a hold fails
AUDIO_TOLD_GAP = 6 * 3600     # "audio is stuck" text, at most this often
AUDIO_QUICK = 12.0            # a stream normally starts in well under 1 s
AUDIO_SLOW = 45.0             # ... one that starts within this is only slow
AUDIO_AGAIN = 60.0            # a first miss is looked at again this soon
UNC_BUNDLE = "com.apple.UserNotificationCenter"
DENY = ("Don’t Allow", "Don't Allow")
OWN_APPS = ("donna", "python")     # their prompts are ours: a person decides
_MIC = re.compile(r"[“\"](.+?)[”\"] would like to access the microphone")
_state = {"lid_at": 0.0, "lid_wait": LID_EVERY, "audio_at": 0.0,
          "audio_misses": 0, "orphan": None, "denied": []}


# ------------------------------------------------------------ the shut lid
PM_SET_CLAMSHELL_SLEEP = 12   # RootDomainUserClient kPMSetClamshellSleepState


def _clamshell_bit(disable: bool) -> bool:
    """Set / clear IOPMrootDomain's clamshell-sleep-disable bit (the one
    powerd owns). True if the kernel took it."""
    try:
        iokit = ctypes.CDLL(ctypes.util.find_library("IOKit"))
        libc = ctypes.CDLL(None)
        iokit.IOServiceMatching.restype = ctypes.c_void_p
        iokit.IOServiceMatching.argtypes = [ctypes.c_char_p]
        iokit.IOServiceGetMatchingService.restype = ctypes.c_uint
        iokit.IOServiceGetMatchingService.argtypes = [ctypes.c_uint,
                                                      ctypes.c_void_p]
        iokit.IOServiceOpen.argtypes = [ctypes.c_uint, ctypes.c_uint,
                                        ctypes.c_uint,
                                        ctypes.POINTER(ctypes.c_uint)]
        iokit.IOConnectCallMethod.argtypes = [
            ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint64),
            ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint),
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]
        task = ctypes.c_uint.in_dll(libc, "mach_task_self_").value
        svc = iokit.IOServiceGetMatchingService(
            0, iokit.IOServiceMatching(b"IOPMrootDomain"))
        if not svc:
            return False
        conn = ctypes.c_uint(0)
        opened = iokit.IOServiceOpen(svc, task, 0, ctypes.byref(conn)) == 0
        iokit.IOObjectRelease(svc)
        if not opened:
            return False
        try:
            val, outs = ctypes.c_uint64(1 if disable else 0), ctypes.c_uint(0)
            return iokit.IOConnectCallMethod(
                conn.value, PM_SET_CLAMSHELL_SLEEP, ctypes.byref(val), 1,
                None, 0, None, ctypes.byref(outs), None, None) == 0
        finally:
            iokit.IOServiceClose(conn.value)
    except Exception as e:
        log.info("clamshell bit not set: %s", e)
        return False


def _until(cond, secs: float, step: float = 0.1) -> bool:
    end = time.monotonic() + secs
    while True:
        if cond():
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(step)


def on_ac() -> bool:
    """On the charger (False on battery, or if it can't be told)."""
    try:
        out = subprocess.run(["pmset", "-g", "batt"], timeout=5,
                             capture_output=True, text=True).stdout
    except Exception:
        return False
    return "AC Power" in out


def hold_lid_awake(settle: bool = True, wait: float = 6.0) -> bool:
    """With the lid shut, bring the Mac fully awake and out of macOS's
    clamshell-sleep cycle. True when it's awake (or the lid is open).

    powerd sets the disable bit as the Mac goes dark and clears it ~10 s
    after each wake. The kernel looks at the lid only when the bit changes,
    and that clear is what sends it back to sleep. Cleared by us while the
    Mac is dark, powerd's own clear becomes a no-op and the Mac stays up
    until something else makes the kernel look again (the lid moves, the
    charger is pulled); tick() then does this again, on the charger only.

    settle: the Mac is awake but may be seconds from that clear (it woke
    for this call). Clear the bit now, so it goes dark here and not while
    the phone rings."""
    if not facetime.lid_closed():
        return not facetime.dark()
    if settle and not facetime.dark():
        _clamshell_bit(False)
        _until(facetime.dark, 3.0)
    if facetime.dark():
        _clamshell_bit(False)
        facetime._declare_activity()
        if not _until(lambda: not facetime.dark(), wait, 0.25):
            log.info("the lid is shut and the Mac stayed dark")
            return False
        log.info("lid shut: the Mac is held awake")
    return True


# ------------------------------------------------------------ stuck audio
_PROBE = ("import sys, time, sounddevice as sd\n"
          "s = sd.OutputStream(device=sys.argv[1], channels=1,"
          " samplerate=48000)\n"
          "s.start(); time.sleep(0.05); s.stop(); s.close()\n")


def audio_stuck(device: str, timeout: float = AUDIO_QUICK) -> bool:
    """coreaudiod isn't starting streams: opening one on `device` hangs.
    In a subprocess, so a hang never takes one of Donna's threads (or
    PortAudio's lock) with it. A missing device isn't "stuck"."""
    try:
        subprocess.run([sys.executable, "-c", _PROBE, device],
                       timeout=timeout, capture_output=True)
        return False
    except subprocess.TimeoutExpired:
        return True
    except Exception as e:
        log.info("audio probe didn't run: %s", e)
        return False


def prompts() -> list:
    """Permission pop-ups waiting on the screen: [(text, AX window)]."""
    root = facetime.app_element(UNC_BUNDLE)
    if root is None:
        return []
    out = []
    for w in facetime.attr(root, "AXWindows") or []:
        words = [t for t in facetime.texts(w) if not t.startswith("_NS:")
                 and not t.startswith("action-button")]
        out.append((" ".join(words), w))
    return out


def dismiss_mic_prompt() -> str:
    """Press "Don't Allow" on another app's microphone prompt (it grants
    nothing, and the app can be allowed later in System Settings). Returns
    the app's name, "" if nothing was pressed. Donna's own prompts are left
    for a person."""
    for text, win in prompts():
        m = _MIC.search(text)
        if not m:
            continue
        app = m.group(1)
        if any(o in app.lower() for o in OWN_APPS):
            continue
        el, act = facetime.find_control(win, DENY)
        if el is not None and facetime.perform(el, act):
            log.warning("pressed Don't Allow on %s's microphone prompt (it "
                        "was blocking all audio)", app)
            _state["denied"].append(app)     # tick() writes it to the chat
            return app
    return ""


def unblock_audio(device: str, timeout: float = AUDIO_QUICK) -> str:
    """"" when audio streams start within `timeout` (after dismissing a
    blocking prompt if that's what it took), else why they don't."""
    if not audio_stuck(device, timeout):
        return ""
    app = dismiss_mic_prompt()
    if app and not audio_stuck(device, timeout):
        return ""
    waiting = [t for t, _ in prompts()]
    return "my Mac's audio is stuck" + (
        f" behind a pop-up on its screen ({waiting[0][:120]})" if waiting
        else "")


# ------------------------------------------------------------ before a call
def ready(settings) -> str:
    """Get the Mac ready to dial. "" = go ahead, else why no call can be
    placed (the lid is shut and the Mac stayed dark).

    The lid is only held on the charger: on battery a shut lid gets the
    plain wake it always got and sleeps again after the call. Stuck audio
    is unblocked if a prompt is what's holding it, but never stops the
    dial: a call that rings and then drops still wakes them up, and the
    periodic check has told them why."""
    if getattr(settings, "lid_shut_awake", True) and facetime.lid_closed() \
            and on_ac() and not hold_lid_awake():
        return facetime.blocker() or "my Mac's lid is closed, so it's half " \
            "asleep"
    if not facetime.dark():             # no stream starts while it's dark
        why = unblock_audio(settings.call_speak_device)
        if why:
            log.warning("dialing anyway: %s", why)
    return ""


# ------------------------------------------------------------ orphaned ring
def unstick(esc, on_call: bool = False) -> bool:
    """The escalator is "ringing" an escalation that isn't live any more
    (seen on two passes in a row, and not while Donna is on a call): hang
    up, free the call audio, let it dial again. True when it cleared one."""
    ring = esc.ringing
    if not ring or any(e["rid"] == ring[1] for e in esc.live(ring[0])):
        _state["orphan"] = None
        return False
    if on_call:                 # its audio routing is the live call's too:
        return False            # wait for the hang-up
    if _state["orphan"] != ring:
        _state["orphan"] = ring
        return False
    _state["orphan"] = None
    esc.ringing = None
    if not esc.dialer.dry:
        try:
            esc.dialer.hang_up()
        except Exception as e:
            log.info("hang up failed: %s", e)
    esc._release()
    log.warning("cleared a ring left behind by %s (it had ended)", ring[1])
    esc._note(ring[0], f"{ring[1]} ring cleared: it had already ended")
    return True


# ------------------------------------------------------------ every pass
def note_denied(daemon) -> None:
    """Prompts dismissed since the last pass go into the call people's chat
    history: a denied permission should leave a record Donna can see."""
    while _state["denied"]:
        app = _state["denied"][0]       # dropped only once it's written
        for pid in daemon.settings.call_people or []:
            daemon.kb(pid).add_message(
                "event", f"Donna did: pressed Don't Allow on \"{app}\" would "
                "like to access the microphone, a pop-up on her Mac that was "
                "blocking all audio (FaceTime calls dropped on pickup). "
                f"{app} can be allowed again in System Settings > Privacy & "
                "Security > Microphone.", kind="action")
        _state["denied"].pop(0)


def check_audio(daemon, now: float) -> str:
    """The periodic audio check: unblock it, or tell the call people (at
    most every AUDIO_TOLD_GAP) that it needs someone at the Mac. Returns why
    it's stuck ("" = fine).

    Nobody is told on the first miss: a busy Mac can take longer than
    AUDIO_QUICK to start a stream. The check runs again AUDIO_AGAIN later and
    gives the stream AUDIO_SLOW; a stream behind a pop-up never starts, so
    only that second miss is "stuck"."""
    s = daemon.settings
    misses = int(_state.get("audio_misses") or 0)
    why = unblock_audio(s.call_speak_device,
                        AUDIO_SLOW if misses == 1 else AUDIO_QUICK)
    if not why:
        if misses == 1:
            log.info("audio was only slow to start: nobody told")
        _state["audio_misses"] = 0
        return ""
    _state["audio_misses"] = misses + 1
    if not misses:
        log.warning("no audio stream within %.0f s; looking again in %.0f s "
                    "before telling anyone", AUDIO_QUICK, AUDIO_AGAIN)
        every = float(getattr(s, "call_audio_check_mins", 10) or 0) * 60
        _state["audio_at"] = now - every + AUDIO_AGAIN
        return why
    log.warning("%s (missed %d checks in a row)", why, misses + 1)
    for pid in s.call_people or []:
        k = daemon.kb(pid)
        if now - float(k.get("audio_stuck_told") or 0) < AUDIO_TOLD_GAP:
            continue
        from . import supervise     # goes in the periodic status
        if supervise.mode(getattr(daemon, "settings", None)) != "live":
            supervise.inbox("callguard", "needs", f"FaceTime: {why}, so calls drop when you pick "
                            "up; it needs someone at the Mac to clear it", person=pid)
            k.set("audio_stuck_told", now)
        elif daemon.send(pid, f"Heads up: {why}, so FaceTime calls will drop "
                         "when you pick up. It needs someone at the Mac to "
                         "clear it. Text me in the meantime.") is not False:
            k.set("audio_stuck_told", now)
    return why


def tick(daemon, now: float = None) -> None:
    """One pass: clear an orphaned ring, keep a lid-shut Mac on the charger
    awake, and every call_audio_check_mins make sure audio still starts."""
    now = time.time() if now is None else now
    s = daemon.settings
    esc = daemon.escalator
    calls = getattr(daemon, "calls", None)
    on_call = bool(calls is not None and calls.active())
    unstick(esc, on_call)
    if getattr(s, "lid_shut_awake", True) and \
            now - _state["lid_at"] >= _state["lid_wait"]:
        _state["lid_at"] = now
        held = True
        if on_ac() and facetime.lid_closed() and facetime.dark():
            held = hold_lid_awake(settle=False)
        _state["lid_wait"] = LID_EVERY if held else min(
            _state["lid_wait"] * 2, LID_BACKOFF_MAX)
    mins = float(getattr(s, "call_audio_check_mins", 10) or 0)
    if mins > 0 and not on_call and not esc.ringing and \
            now - _state["audio_at"] >= mins * 60 and not facetime.dark():
        _state["audio_at"] = now        # (dark: no stream starts; that's
        check_audio(daemon, now)        # the lid, and check_lid says so)
    if _state["denied"]:
        note_denied(daemon)
