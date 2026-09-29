"""Important reminders: FaceTime Audio until they're acknowledged.

A reminder tagged #important (reminders.txt, _cap_notes.py) that comes due
is texted as usual (daemon.reminders_tick) and handed to the Escalator,
which FaceTime Audio calls the person (only people in call_people) and
keeps re-calling every `escalate_every_mins` until one of:

  - they pick up: Donna says the reminder on the call (a normal
    CallSession, greeting = the reminder) and it is tagged #acked;
  - they text an ack ("ack", "got it", "done", "stop calling" ...) while
    it's live (daemon.handle -> ack_text), or Donna's ack_reminder /
    complete_reminder / snooze_reminder tools change the reminder;
  - the safety stop: `escalate_max_hours` (3) after the first call with no
    answer, one text says she stopped. There's no call-count cap unless
    `escalate_max_calls` is set above 0.

Quiet hours (quiet.py) hold the calls too, until the window ends, unless
escalate_in_quiet_hours, or the reminder's own time is inside quiet hours (a
6am wake-up: daemon.reminders_tick starts it with quiet_ok, it rings at its
time). The reminders file is the source of truth: every
tick re-reads the reminder, so a hand edit (#acked, [x]) stops it as well.

State lives in the person's donna.db (key "escalations"), so a restart
picks up where it was, a ring in flight included (its outcome is read back
from CallHistory). Every step is logged to <data>/logs/escalations.log.

Wake checks (settings.wake_checks): a rule like "Mon/Wed/Fri at 12:30pm,
if they haven't texted since 9am, they may have overslept: call until they
pick up or text anything". Same loop, kind "wake": no reminders-file
entry, any message from them (or a call) stops it, and it stops by itself
at the rule's `until` time if it has one (else the same safety stop).

Workout calls (workouts.py, settings.workout_calls): kind "workout", same
as a wake check (any text or a pickup stops it, `until` ends it) but with its
own greeting and call context, and morning sessions may ring in quiet hours
(the entry's quiet_ok).

Call-backs (call_now): kind "callback", one-off calls right away, when
they ask Donna to call ("call me") or rang her and she couldn't pick up
(calls.CallWatcher sees the missed call in CallHistory). Like a wake check
(any text or a pickup stops it), ignores quiet hours, and ends by itself
CALLBACK_SECS after it starts. If a call can't be placed they get a text
at once saying why.

Before dialing, the dialer's ready() (callguard.py) gets the Mac awake with
the lid held and unblocks audio stuck behind a pop-up; if the Mac stays dark
no call is tried. An escalation that ends while its call is being set up
(their text lands mid-dial) is hung up, never left "ringing".

Dialers: FaceTimeDialer (real, facetime.py) or DryRunDialer
(escalate_dry_run: logs "would call", never touches FaceTime; its calls
ring until the ring timeout, then count as missed). Tests pass fakes.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time

from . import persons, quiet

log = logging.getLogger("donna.escalate")

KEY = "escalations"
NO_START_SECS = 30.0         # a placed call that never shows up: missed
RING_CAP_SECS = 100.0        # a ring still undecided this long: connected
FAIL_TEXT_AFTER = 3          # consecutive calls that couldn't be placed
NO_FILE = ("wake", "workout", "callback")  # no reminders-file entry: any text stops them
KIND_LABEL = {"wake": "wake-up check", "workout": "workout",
              "callback": "call-back"}
CALLBACK_SECS = 9 * 60       # a call-back tries this long (every 4 min)

# Whole-message acks, and phrases that ack inside a short message.
_ACK_WHOLE = {"ack", "acked", "ackd", "acknowledged", "acknowledge", "ok",
              "okay", "k", "kk", "done", "got it", "gotit", "on it", "seen",
              "yes", "yep", "yeah", "ya", "yup", "will do", "roger", "copy",
              "understood", "noted", "im up", "i'm up", "awake", "stop",
              "👍", "👌", "✅"}
_ACK_PHRASES = ("ack", "acked", "acknowledge", "got it", "gotit", "done",
                "on it", "stop calling", "stop", "i'm up", "im up", "awake",
                "saw it", "seen it", "will do", "i know", "heard you",
                "quit calling", "no more calls", "👍", "✅")
_DONE_WORDS = ("done", "finished", "submitted", "turned it in", "did it",
               "completed")
_NEGATION = re.compile(r"\b(not|n't|nt|never|no)\b")


def ack_verdict(text: str):
    """None (not an ack) | "ack" | "done" (they say it's finished)."""
    low = " ".join(str(text or "").lower().replace("’", "'").split())
    bare = re.sub(r"[^\w' 👍👌✅]", "", low).strip()
    if not bare:
        return None
    words = bare.split()
    if bare in _ACK_WHOLE:
        verdict = "ack"
    elif len(words) <= 8 and any(re.search(r"(?<!\w)" + re.escape(p)
                                           + r"(?!\w)", bare)
                                 for p in _ACK_PHRASES):
        verdict = "ack"
    else:
        return None
    if _NEGATION.search(bare) and not re.search(r"\bstop|\bquit|no more",
                                                bare):
        return None                     # "not done yet", "no idea"
    if any(re.search(r"\b" + w + r"\b", bare) for w in _DONE_WORDS):
        return "done"
    return verdict


# ------------------------------------------------------------ dialers
class FaceTimeDialer:
    """Real FaceTime Audio calls (facetime.py)."""
    dry = False

    def __init__(self, dump_path: str = None):
        self.dump_path = dump_path

    def place(self, handle: str) -> bool:
        from . import facetime
        return facetime.place_call(handle, dump_path=self.dump_path)

    def state(self, placed_at: float, now: float) -> str:
        from . import facetime
        return facetime.outgoing_state(placed_at, now)

    def hang_up(self) -> bool:
        from . import facetime
        return facetime.hang_up()

    def blocker(self) -> str:
        from . import facetime
        return facetime.blocker()

    def ready(self, settings) -> str:
        """Before dialing: the Mac awake (lid held if shut), audio
        unblocked. "" = go ahead, else why no call can be placed."""
        from . import callguard
        return callguard.ready(settings)


class DryRunDialer:
    """Never calls: records what it would have done."""
    dry = True

    def __init__(self, ring_secs: float = 60.0):
        self.ring_secs = ring_secs
        self.placed = []                 # [(ts, handle)]
        self.hung_up = 0

    def place(self, handle: str) -> bool:
        self.placed.append((time.time(), handle))
        return True

    def state(self, placed_at: float, now: float) -> str:
        return "missed" if now - placed_at >= self.ring_secs else "ringing"

    def hang_up(self) -> bool:
        self.hung_up += 1
        return True


# ------------------------------------------------------------ escalator
class Escalator:
    """One per daemon; tick() from the donna-calls thread (about every
    second), start() from the reminders tick, ack_text() from handle()."""

    def __init__(self, hub, dialer=None, clock=None):
        self.hub = hub
        self._dialer = dialer
        self.clock = clock or time.time
        self.lock = threading.RLock()
        self.prep = None                 # audio prepared for the ring
        self.ringing = None              # (pid, rid) of the call in flight
        self.log_path = os.path.join(hub.root, "logs", "escalations.log") \
            if getattr(hub, "root", None) else None

    # ---- plumbing
    @property
    def settings(self):
        return self.hub.settings

    @property
    def dialer(self):
        if self._dialer is not None:
            return self._dialer
        if getattr(self.settings, "escalate_dry_run", False):
            if not isinstance(getattr(self, "_dry", None), DryRunDialer):
                self._dry = DryRunDialer()
            return self._dry
        if not isinstance(getattr(self, "_real", None), FaceTimeDialer):
            dump = os.path.join(self.hub.root, "logs",
                                "facetime-out-ax.txt") \
                if getattr(self.hub, "root", None) else None
            self._real = FaceTimeDialer(dump)
        return self._real

    def _note(self, pid: str, msg: str) -> None:
        log.info("%s: %s", pid, msg)
        if not self.log_path:
            return
        try:
            os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
            with open(self.log_path, "a") as fh:
                fh.write(time.strftime("%Y-%m-%d %H:%M:%S ",
                                       time.localtime(self.clock()))
                         + f"[{pid}]{' [dry run]' if self.dialer.dry else ''}"
                         f" {msg}\n")
        except OSError:
            pass

    def _event(self, pid: str, text: str) -> None:
        try:
            self.hub.kb(pid).add_message("event", text, kind="action")
        except Exception as e:
            log.info("escalation event not logged: %s", e)

    def _load(self, pid: str) -> dict:
        return dict(self.hub.kb(pid).get(KEY) or {})

    def _save(self, pid: str, esc: dict) -> None:
        self.hub.kb(pid).set(KEY, esc)

    def _notes(self):
        from . import _cap_notes
        return _cap_notes

    def enabled_for(self, pid: str) -> bool:
        s = self.settings
        return bool(getattr(s, "escalate_calls", True)) and \
            pid in (s.call_people or [])

    def handle(self, pid: str) -> str:
        """Where to call them: escalate_handle, else their phone number from
        Messages, else their Apple ID email."""
        h = str(getattr(self.settings, "escalate_handle", "") or "").strip()
        if h:
            return h
        try:
            hs = [str(x) for x in self.hub.io.handles(pid) if x]
        except Exception:
            hs = []
        phones = [x for x in hs if "@" not in x and
                  len(re.sub(r"\D", "", x)) >= 10]
        return (phones or hs or [""])[0]

    # ---- queries
    def live(self, pid: str) -> list:
        """Escalations still calling (or waiting to call) for pid."""
        return [e for e in self._load(pid).values()
                if e.get("status") == "live"]

    def busy(self) -> str:
        """Why a restart now would cut into a call ("" = fine)."""
        return "placing an important-reminder call" if self.ringing else ""

    # ---- start / stop
    def start(self, pid: str, reminder: dict) -> bool:
        """A due important reminder: begin calling (at once, or when quiet
        hours end)."""
        if not self.enabled_for(pid):
            return False
        rid = str(reminder.get("id") or "")
        if not rid:
            return False
        with self.lock:
            esc = self._load(pid)
            cur = esc.get(rid)
            due = str(reminder.get("due") or "")
            if cur and cur.get("status") == "live":
                return False
            if cur and cur.get("due") == due and cur.get("status") != "live":
                return False             # already escalated this due time
            now = self.clock()
            esc[rid] = {"rid": rid, "text": str(reminder.get("text") or ""),
                        "due": due, "status": "live", "started": now,
                        "attempts": 0, "failures": 0, "next_at": now,
                        "placed_at": 0.0, "last": "",
                        "kind": reminder.get("kind") or "reminder",
                        "until": float(reminder.get("until") or 0)}
            for extra in ("greeting", "reason", "style", "quiet_ok"):
                if reminder.get(extra) not in (None, ""):
                    esc[rid][extra] = reminder[extra]
            self._save(pid, esc)
        self._note(pid, f"{rid} escalating: {esc[rid]['text'][:120]}")
        return True

    def _finish(self, pid: str, rid: str, status: str, why: str) -> dict:
        with self.lock:
            esc = self._load(pid)
            e = esc.get(rid)
            if not e:
                return {}
            e.update(status=status, ended=self.clock(), last=why)
            ringing = self.ringing == (pid, rid)
            self._save(pid, esc)
        if ringing:
            self.ringing = None
            if status != "answered":
                try:
                    self.dialer.hang_up()
                except Exception as err:
                    log.info("hang up failed: %s", err)
                self._release()
        self._note(pid, f"{rid} {status}: {why}")
        return e

    def ack(self, pid: str, rids=None, how: str = "text",
            done: bool = False) -> list:
        """Acknowledge live escalations (all, or those in rids): tag the
        reminder #acked (or mark it done), stop calling. Returns them."""
        notes = self._notes()
        out = []
        for e in self.live(pid):
            if rids and e["rid"] not in rids:
                continue
            try:
                if e.get("kind") in NO_FILE:
                    pass                 # no reminders-file entry
                elif done:
                    notes.complete_reminder(pid, e["rid"])
                else:
                    notes.ack_reminder(pid, e["rid"])
            except Exception as err:
                log.warning("couldn't tag %s acked: %s", e["rid"], err)
            out.append(self._finish(pid, e["rid"], "acked",
                                    f"acked by {how}"))
        return out

    def ack_text(self, pid: str, text: str) -> list:
        """Their text, if it acks what's calling them now: stop, and
        return the acked escalations ([] = not an ack / nothing live)."""
        live = self.live(pid)
        if not live:
            return []
        how = f"text {text.strip()[:40]!r}"
        wake = [e["rid"] for e in live if e.get("kind") in NO_FILE]
        out = self.ack(pid, wake, how=how) if wake else []   # any text
        verdict = ack_verdict(text)
        if verdict is not None and len(wake) < len(live):
            out += self.ack(pid, [e["rid"] for e in live
                                  if e.get("kind") not in NO_FILE],
                            how=how, done=verdict == "done")
        return out

    def call_now(self, pid: str, why: str, greeting: str = "") -> str:
        """FaceTime them right away (a call-back): "calling", "already
        calling" (a live escalation is moved up to now) or why not."""
        if not self.enabled_for(pid):
            return "calls are switched off for them"
        now = self.clock()
        live = self.live(pid)
        if live:
            for e in live:
                if not e.get("placed_at"):
                    self._update(pid, e["rid"], next_at=now)
            return "already calling"
        rid = "callback-" + time.strftime("%Y%m%d-%H%M%S",
                                          time.localtime(now))
        name = persons.get(pid).name
        self.start(pid, {"id": rid, "text": why, "due": rid,
                         "kind": "callback", "until": now + CALLBACK_SECS,
                         "quiet_ok": True, "reason": "a call-back: " + why,
                         "greeting": greeting or
                         f"Hey {name}, it's Donna. What's up?"})
        return "calling"

    # ---- the loop
    @property
    def workouts(self):
        if getattr(self, "_workouts", None) is None:
            from . import workouts
            self._workouts = workouts.WorkoutCalls(self.hub, self)
        return self._workouts

    def tick(self) -> None:
        try:
            self.wake_tick()
        except Exception as e:
            log.warning("wake check failed: %s", e)
        try:
            if getattr(self.settings, "workout_calls", False):
                self.workouts.tick()
        except Exception as e:
            log.warning("workout calls failed: %s", e)
        for pid in persons.IDS:
            if not self.enabled_for(pid) and not self.live(pid):
                continue
            try:
                self._tick_person(pid)
            except Exception as e:
                log.warning("escalation tick failed for %s: %s", pid, e)

    def _still_wanted(self, pid: str, e: dict):
        """(True, "") or (False, why) from the reminder file."""
        if e.get("kind") in NO_FILE:
            if last_heard(self.hub.kb(pid)) > e["started"]:
                return False, "they texted"
            if e.get("until") and self.clock() >= e["until"]:
                return False, "past the cutoff"
            return True, ""
        r = self._notes().get_reminder(pid, e["rid"])
        if r is None:
            return False, "reminder deleted"
        if r.get("done"):
            return False, "marked done"
        if r.get("acked"):
            return False, "acked"
        if not r.get("important"):
            return False, "no longer important"
        if r.get("due") is not None and not r.get("surfaced"):
            return False, "snoozed"
        return True, ""

    def _tick_person(self, pid: str) -> None:
        for e in self.live(pid):
            ok, why = self._still_wanted(pid, e)
            if not ok:
                self._finish(pid, e["rid"], "acked" if why in (
                    "acked", "marked done", "they texted") else "stopped",
                    why)
                continue
            if e.get("placed_at"):
                self._watch_ring(pid, e)
            elif self.ringing is None and self.clock() >= e["next_at"]:
                self._maybe_call(pid, e)
            if self.ringing is not None:
                return                   # one call at a time

    def _update(self, pid: str, rid: str, **kw) -> dict:
        with self.lock:
            esc = self._load(pid)
            esc[rid].update(**kw)
            self._save(pid, esc)
            return esc[rid]

    def _on_a_call(self) -> bool:
        calls = getattr(self.hub, "calls", None)
        return bool(calls is not None and calls.active())

    def _maybe_call(self, pid: str, e: dict) -> None:
        s = self.settings
        now = self.clock()
        if quiet.in_window(s, now) and not e.get("quiet_ok") and \
                not getattr(s, "escalate_in_quiet_hours", False):
            end = quiet_end(s, now)
            self._update(pid, e["rid"], next_at=end, last="quiet hours")
            self._note(pid, f"{e['rid']} quiet hours: first call at "
                       + time.strftime("%-I:%M %p", time.localtime(end)))
            return
        if self._on_a_call():
            self._update(pid, e["rid"], next_at=now + 60,
                         last="on a call already")
            return
        if self._over_cap(e, now):
            self._give_up(pid, e)
            return
        handle = self.handle(pid)
        if not handle:
            self._finish(pid, e["rid"], "stopped", "no handle to call")
            return
        attempt = e["attempts"] + 1
        name = persons.get(pid).name
        greeting = e.get("greeting") or (
                    f"Hey {name}, it's Donna. {e['text']} Just making sure "
                    "you're up. Anything you need?"
                    if e.get("kind") == "wake" else
                    f"Hey {name}, it's Donna, calling about an important "
                    f"reminder: {e['text']}. I'll stop calling now. "
                    "Anything you need?")
        placed_at = self.clock()
        why = self._not_ready()
        if why:                         # the Mac stayed dark: no card to press
            self._not_placed(pid, e, attempt, placed_at, why)
            return
        if not self.dialer.dry:
            self.prep = self._prepare(pid, greeting)
        if not self._is_live(pid, e["rid"]):    # ended while the voice warmed up
            self._release()
            return
        placed_at = self.clock()
        self._note(pid, f"{e['rid']} call {attempt} to {handle}"
                   + (" (would call)" if self.dialer.dry else ""))
        try:
            ok = self.dialer.place(handle)
        except Exception as err:
            log.warning("placing the call failed: %s", err)
            ok = False
        if not ok:
            self._not_placed(pid, e, attempt, placed_at, self._blocker())
            return
        with self.lock:                 # _finish() looks at ringing under it
            live = self._is_live(pid, e["rid"])
            if live:
                self.ringing = (pid, e["rid"])
        if not live:                    # ended while it dialed (Oct 1: the
            try:                        # ring stayed "in flight" for good)
                self.dialer.hang_up()
            except Exception as err:
                log.info("hang up failed: %s", err)
            self._release()
            self._note(pid, f"{e['rid']} call {attempt} hung up: it ended "
                       "while dialing")
            return
        self._update(pid, e["rid"], attempts=attempt, failures=0,
                     placed_at=placed_at, last="ringing",
                     first_at=e.get("first_at") or placed_at)
        self._event(pid, f"Donna did: FaceTime Audio call {attempt} to "
                    f"{name} about {KIND_LABEL.get(e.get('kind'), 'important reminder')} {e['rid']} "
                    f"({e['text'][:120]})"
                    + (" [dry run: no real call]" if self.dialer.dry else ""))

    def _is_live(self, pid: str, rid: str) -> bool:
        return (self._load(pid).get(rid) or {}).get("status") == "live"

    def _not_ready(self) -> str:
        """Why a call placed now would fail ("" = ready, and always "" in
        a dry run / with a test dialer that has no ready())."""
        fn = getattr(self.dialer, "ready", None)
        try:
            return str(fn(self.settings) or "") if callable(fn) else ""
        except Exception as err:
            log.info("call readiness unknown: %s", err)
            return ""

    def _not_placed(self, pid: str, e: dict, attempt: int, placed_at: float,
                    why: str) -> None:
        """A call that couldn't be placed: try again in escalate_every_mins,
        and text them why (a call-back at once, a reminder after
        FAIL_TEXT_AFTER in a row)."""
        self._release()
        if not self._is_live(pid, e["rid"]):
            return                      # it ended meanwhile: nothing to say
        fails = e.get("failures", 0) + 1
        self._update(pid, e["rid"], attempts=attempt, failures=fails,
                     placed_at=0.0, last="couldn't place the call",
                     next_at=placed_at + self._every(),
                     first_at=e.get("first_at") or placed_at)
        self._note(pid, f"{e['rid']} call {attempt} couldn't be placed"
                   + (f": {why}" if why else ""))
        because = f" ({why})" if why else ""
        if e.get("kind") == "callback":
            if fails == 1:
                self.hub.send(pid, "Tried to FaceTime you back but the "
                              f"call wouldn't go through{because}. "
                              "Text me instead, I'm here.")
        elif fails == FAIL_TEXT_AFTER:
            self.hub.send(pid, f"Important: {e['text']}. I tried to "
                          "FaceTime you but the call wouldn't go "
                          f"through{because}. Reply \"ack\" so I know "
                          "you saw it.")

    def _blocker(self) -> str:
        """Why FaceTime can't work right now, for the texts ("" = unknown
        or fine, and always "" in a dry run / with a test dialer)."""
        fn = getattr(self.dialer, "blocker", None)
        try:
            return str(fn() or "") if callable(fn) else ""
        except Exception:
            return ""

    def _watch_ring(self, pid: str, e: dict) -> None:
        now = self.clock()
        with self.lock:
            if not self._is_live(pid, e["rid"]):
                return                  # acked since this pass listed it
            self.ringing = (pid, e["rid"])
        try:
            st = self.dialer.state(e["placed_at"], now)
        except Exception as err:
            log.info("call state unknown: %s", err)
            st = "ringing"
        waited = now - e["placed_at"]
        if st == "none" and waited > NO_START_SECS:
            st = "missed"
        elif st in ("ringing", "none") and waited > RING_CAP_SECS:
            st = "connected"            # still up this long: talking
        if st == "connected":
            self._picked_up(pid, e)
        elif st == "answered_ended":
            self._release()
            self.ringing = None
            self._ack_pickup(pid, e, "picked up (short call)")
        elif st == "missed":
            self._release()
            self.ringing = None
            nxt = now + self._every()
            e = self._update(pid, e["rid"], placed_at=0.0, next_at=nxt,
                             last="no answer")
            if self._over_cap(e, nxt):
                self._give_up(pid, e)
                return
            self._note(pid, f"{e['rid']} call {e['attempts']}: no answer; "
                       "next " + time.strftime("%-I:%M %p",
                                               time.localtime(nxt)))

    def _ack_pickup(self, pid: str, e: dict, why: str) -> None:
        wake = e.get("kind") in NO_FILE
        if not wake:
            try:
                self._notes().ack_reminder(pid, e["rid"])
            except Exception as err:
                log.warning("couldn't tag %s acked: %s", e["rid"], err)
        self._finish(pid, e["rid"], "answered", why)
        self._event(pid, f"(call) {persons.get(pid).name} picked up Donna's "
                    + (f"{KIND_LABEL.get(e.get('kind'), 'wake-up check')} call ({e['text'][:120]}); calls "
                       "stopped." if wake else
                       f"call about important reminder {e['rid']} "
                       f"({e['text'][:120]}); it's acked, calls stopped."))

    def _picked_up(self, pid: str, e: dict) -> None:
        prep, self.prep = self.prep, None
        self.ringing = None
        self._ack_pickup(pid, e, "picked up")
        if self.dialer.dry:
            return
        calls = getattr(self.hub, "calls", None)
        if prep is not None and calls is not None:
            try:
                calls.start_session(pid, prep, self.clock(),
                                    reason=e.get("reason") or (
                                        ("a wake-up check: " if
                                         e.get("kind") == "wake" else
                                         "an important reminder: ")
                                        + e["text"][:200]),
                                    placed_at=e["placed_at"])
                return
            except Exception as err:
                log.warning("couldn't talk on the reminder call: %s", err)
                self._release(prep)
        # No voice ready: say it in a text instead, and hang up.
        try:
            self.dialer.hang_up()
        except Exception:
            pass
        self.hub.send(pid, "You picked up, but my call voice wasn't ready. "
                      + (e["text"] if e.get("kind") in NO_FILE else
                         f"The reminder: {e['text']}"))

    def _over_cap(self, e: dict, at: float) -> bool:
        """The safety stop: escalate_max_calls (if > 0) calls made, or the
        next call would come escalate_max_hours after the first one."""
        s = self.settings
        cap = int(getattr(s, "escalate_max_calls", 0) or 0)
        if cap > 0 and e["attempts"] >= cap:
            return True
        hours = float(getattr(s, "escalate_max_hours", 3) or 0)
        first = e.get("first_at") or 0
        return bool(hours > 0 and first and at - first >= hours * 3600)

    def _give_up(self, pid: str, e: dict) -> None:
        n = e["attempts"]
        mins = (self.clock() - (e.get("first_at") or e["started"])) / 60
        span = f"{mins / 60:.1f}".rstrip("0").rstrip(".") + " hours" \
            if mins >= 90 else f"{mins:.0f} min"
        self._finish(pid, e["rid"], "gave_up",
                     f"no answer after {n} calls over {span}")
        self.hub.send(pid, f"Called you {n} times over {span}, no answer. "
                      "Hit my safety limit, so I'm stopping the calls. "
                      "Text me when you see this."
                      if e.get("kind") in NO_FILE else
                      f"Called you {n} times over {span} about: {e['text']}. "
                      "Hit my safety limit, so I'm stopping the calls; it's "
                      "still on your list. Reply \"ack\" when you see this.")

    def _every(self) -> float:
        return 60.0 * float(getattr(self.settings, "escalate_every_mins", 4)
                            or 4)

    # ---- wake checks
    def wake_tick(self) -> list:
        """Fire each wake-check rule once on its days, at its time (up to
        its `until`): skip if they've texted since `since` today, else text
        them and start calling. Returns what fired / skipped."""
        out = []
        for rule in getattr(self.settings, "wake_checks", None) or []:
            pid = rule.get("person")
            if pid not in persons.IDS or not self.enabled_for(pid):
                continue
            now = self.clock()
            lt = quiet.local(now, self.settings)
            days = [str(d).lower()[:3] for d in rule.get("days") or []]
            if lt.strftime("%a").lower() not in days:
                continue
            at, since, until = (_at(lt, rule.get(k)) for k in
                                ("at", "since", "until"))
            if at is None or now < at or (until and now >= until) or \
                    (not until and now >= at + 3600):
                continue
            k = self.hub.kb(pid)
            key = f"{rule.get('name') or rule.get('at')}"
            fired = dict(k.get("wake_fired") or {})
            today = lt.strftime("%Y-%m-%d")
            if fired.get(key) == today:
                continue
            fired[key] = today
            k.set("wake_fired", fired)
            heard = last_heard(k)
            if since is not None and heard >= since:
                self._note(pid, f"wake check {key}: skipped, they texted at "
                           + quiet.local(heard, self.settings)
                           .strftime("%-I:%M %p"))
                out.append((pid, key, "skipped"))
                continue
            text = str(rule.get("text") or "Haven't heard from you today.")
            rid = f"wake-{today}-{key}".replace(":", "")
            self.start(pid, {"id": rid, "text": text, "due": today,
                             "kind": "wake", "until": until or 0})
            self.hub.send(pid, str(rule.get("message") or
                                   f"{text} Calling you now; pick up or "
                                   "text me anything and I'll stop."))
            self._event(pid, f"Donna did: wake-up check {key} (no text from "
                        f"them since {rule.get('since')}): calling until they "
                        "pick up or text anything.")
            out.append((pid, key, "calling"))
        return out

    # ---- audio for the pickup (calls.CallWatcher does the work)
    def _prepare(self, pid: str, greeting: str):
        calls = getattr(self.hub, "calls", None)
        if calls is None:
            try:
                from . import calls as callsmod
                calls = self.hub.calls = callsmod.CallWatcher(self.hub)
            except Exception as e:
                log.info("no call watcher: %s", e)
                return None
        try:
            from . import callaudio, ears
            s = self.settings
            missing = callaudio.readiness(s.call_listen_device,
                                          s.call_speak_device, ears.status())
            if missing:
                log.warning("reminder call without a voice: %s", missing)
                return None
            return calls.prepare(pid, greeting)
        except Exception as e:
            log.warning("couldn't prepare call audio: %s", e)
            return None

    def _release(self, prep=None) -> None:
        prep = prep or self.prep
        self.prep = None
        calls = getattr(self.hub, "calls", None)
        if prep and calls is not None:
            try:
                calls.release(prep)
            except Exception as e:
                log.info("release failed: %s", e)


def _at(lt, hhmm):
    """Epoch seconds for 'HH:MM' on local datetime lt's day (None if unset)."""
    m = re.match(r"^\s*(\d{1,2}):(\d\d)\s*$", str(hhmm or ""))
    if not m:
        return None
    return lt.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0,
                      microsecond=0).timestamp()


def last_heard(k) -> float:
    """When they last reached Donna: a text (any kind: chat, AJAP reply,
    sign-in code, voice memo) or something said on a call."""
    ts = float(k.get(quiet.LAST_IN_KEY) or 0)
    try:
        row = k.last_message("user")
        if row:
            ts = max(ts, float(row.get("ts") or 0))
    except Exception:
        pass
    return ts


def quiet_end(settings, now: float) -> float:
    """Epoch seconds when the current quiet window ends."""
    import datetime
    lt = quiet.local(now, settings)
    end = lt.replace(hour=int(getattr(settings, "quiet_end_hour", 8)),
                     minute=0, second=0, microsecond=0)
    if end <= lt:
        end += datetime.timedelta(days=1)
    return end.timestamp()
