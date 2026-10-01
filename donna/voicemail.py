"""FaceTime's voicemail answering is not them picking up.

Oct 1, 12:36pm: the first call through the repaired path rang ~30 s, then
"... is not available. At the tone, please record your message." answered.
FaceTime showed a connected call, so the escalator counted a pickup, acked
the reminder and stopped calling. A 6am wake-up would have ended at its
first unanswered ring.

tick(daemon) runs on each pass of the donna-calls thread. For a call Donna
placed it reads what the call heard first; a voicemail greeting means: hang
up, take the ack back, and keep calling like any call nobody answered.
This module is new, so a hot deploy loads it without a restart, and it works
against the Escalator and CallSession already in memory.
"""
from __future__ import annotations

import logging
import re
import time

from . import facetime

log = logging.getLogger("donna.voicemail")

WINDOW = 45.0                 # the greeting is in the call's first seconds
GIVE_UP = 600.0               # a call that never wraps up: stop waiting
# One of these is a greeting; so are two of the weaker ones ("did the last
# one go to voicemail?" from the person themselves is not).
_STRONG = re.compile(
    r"record (?:your|a) (?:voice ?)?message|at the tone|"
    r"after the (?:tone|beep)|finished recording", re.I)
_WEAK = [re.compile(p, re.I) for p in (
    r"is(?: not|n['’]t) available|\bunavailable\b",
    r"voice ?mail",
    r"leave (?:a|your|me a) (?:voice ?)?message",
    r"you(?:['’]ve| have) reached",
    r"(?:can(?:['’]|no)?t|unable to) (?:take|answer|come to) "
    r"(?:your|the) (?:call|phone)",
    r"you may hang up")]
_state = {"judged": None, "pending": None, "pending_at": 0.0}


def is_greeting(text: str) -> bool:
    text = str(text or "")
    return bool(_STRONG.search(text)) or \
        sum(1 for w in _WEAK if w.search(text)) >= 2


def heard_first(sess, within: float = WINDOW) -> str:
    """What the other end said in the call's first `within` seconds."""
    name = sess.person.name
    return " ".join(t for ts, who, t in list(sess.transcript)
                    if who == name and ts - sess.started <= within)


def tick(daemon, now: float = None) -> bool:
    """One pass. True when a voicemail pickup was just undone."""
    now = time.time() if now is None else now
    if _state["pending"] is not None:
        return _keep_calling(daemon, now)
    calls = getattr(daemon, "calls", None)
    sess = getattr(calls, "session", None)
    if sess is None or not getattr(sess, "reason", "") or \
            _state["judged"] is sess:
        return False                    # no call, or they called Donna
    if not sess.is_alive() and now - sess.started > WINDOW + 15:
        _state["judged"] = sess         # first seen long over (this module
        return False                    # was just loaded): old news
    if is_greeting(heard_first(sess)):
        _state["judged"] = _state["pending"] = sess
        _state["pending_at"] = now
        log.warning("call %s: voicemail answered, not %s; hanging up",
                    sess.call_id, sess.person_id)
        if sess.is_alive():
            sess.stop()
            try:
                facetime.hang_up()
            except Exception as e:
                log.info("hang up failed: %s", e)
        return _keep_calling(daemon, now)
    if now - sess.started > WINDOW + 15 or not sess.is_alive():
        _state["judged"] = sess         # a person (or nothing was heard)
    return False


def _keep_calling(daemon, now: float) -> bool:
    """Once the voicemail call has wrapped up: the escalation it "answered"
    goes back to calling, as after any call nobody picked up. Not if they
    texted since the call connected (that text found nothing live to stop)."""
    sess = _state["pending"]
    if now - _state["pending_at"] > GIVE_UP:
        _state["pending"] = None
        log.warning("call %s: gave up waiting to resume the calls",
                    sess.call_id)
        return False
    if sess.is_alive():
        return False                    # still hanging up / summarising
    from . import _cap_notes, escalate, quiet
    esc, pid = daemon.escalator, sess.person_id
    with esc.lock:
        every = esc._load(pid)
        near = [e for e in every.values() if e.get("status") == "answered"
                and abs(float(e.get("ended") or 0) - sess.started) < 120]
        if not near:
            _state["pending"] = None
            return False
        e = max(near, key=lambda x: float(x.get("ended") or 0))
        if float(daemon.kb(pid).get(quiet.LAST_IN_KEY) or 0) > sess.started:
            _state["pending"] = None    # e.g. declined it and texted "up":
            esc._note(pid, f"{e['rid']} voicemail answered, but they texted "
                      "since: calls stay stopped")
            return False
        if e.get("kind") not in escalate.NO_FILE:
            try:                        # the pickup tagged it #acked
                _cap_notes.set_important(pid, e["rid"], True)
            except Exception as err:
                log.warning("couldn't un-ack %s: %s", e["rid"], err)
        nxt = now + esc._every()
        e.update(status="live", placed_at=0.0, last="voicemail",
                 started=now, next_at=nxt)   # started: what the voicemail
        e.pop("ended", None)                 # said isn't "they texted"
        esc._save(pid, every)
        _state["pending"] = None
    esc._note(pid, f"{e['rid']} call {e.get('attempts', 0)}: voicemail "
              "answered, not them; next "
              + time.strftime("%-I:%M %p", time.localtime(nxt)))
    try:
        daemon.kb(pid).add_message(
            "event", "Donna did: that pickup was FaceTime's voicemail, not "
            f"{sess.person.name}. Hung up; {e['rid']} ({e['text'][:120]}) is "
            "not acked and she keeps calling until they really pick up or "
            "text.", kind="action")
    except Exception as err:
        log.info("voicemail event not logged: %s", err)
    return True
