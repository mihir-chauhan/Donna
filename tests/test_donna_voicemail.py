"""A call Donna placed that FaceTime's voicemail answered is not a pickup:
hang up, un-ack, keep calling. Fake session, fake dialer, fake clock."""
import types

import pytest

from donna import _cap_notes as notes
from donna import facetime, persons, voicemail

from tests.test_donna import FakeLLM, fake_llm, root  # noqa: F401
from tests.test_donna_escalate import (FakeCalls, FakeDialer,  # noqa: F401
                                       clock, donna, esc, pa3, run)

GREETING = ("is not available. At the tone, please record your message. "
            "When you have finished recording, you may hang up.")


class Session:
    """What calls.CallSession exposes: who, why, when, what was heard."""

    def __init__(self, started, reason="an important reminder: PA3"):
        self.person_id = "alex"
        self.person = persons.get("alex")
        self.reason = reason
        self.started = started
        self.call_id = "abc12345"
        self.transcript = []
        self.alive = True
        self.stopped = 0

    def hears(self, text, after=6.0, who=None):
        self.transcript.append((self.started + after,
                                who or self.person.name, text))

    def is_alive(self):
        return self.alive

    def stop(self):
        self.stopped += 1


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(voicemail, "_state", {"judged": None, "pending": None,
                                              "pending_at": 0.0})
    hung = []
    monkeypatch.setattr(facetime, "hang_up", lambda: hung.append(1) or True)
    return hung


@pytest.fixture
def picked_up(donna, esc, clock):
    """The important reminder r1 was just "picked up": acked, calls over."""
    esc.dialer.outcomes = ["connected"]
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    run(donna, esc, clock, 40)
    assert notes.get_reminder("alex", "r1")["acked"]
    assert esc.live("alex") == [] and len(esc.dialer.placed) == 1
    sess = Session(clock.t - 10)
    donna.calls.session = sess
    return sess


@pytest.mark.parametrize("text,vm", [
    (GREETING, True),
    ("Alex Rivera is not available. At the tone, please record your "
     "message.", True),
    ("Please leave a message after the beep.", True),
    ("The person you are calling can't take your call right now. Please "
     "leave a message.", True),
    ("You've reached my voicemail.", True),
    ("Hello?", False),
    ("Yeah I'm up, thanks Donna.", False),
    ("What time is it? I'm available after ten.", False),
    ("Hi, I got your voicemail, I'm up.", False),      # one weak phrase:
    ("Did the last one go to voicemail?", False),      # a person talking
    ("Sorry, I can't take the call right now.", False),
    ("The pool is not available till seven.", False),
    ("Did you leave a message earlier?", False),
    ("Alex Rivera is not available.", False),        # until the rest comes
    ("", False),
])
def test_greeting(text, vm):
    assert voicemail.is_greeting(text) is vm


def test_voicemail_pickup_is_undone_and_the_calls_go_on(donna, esc, clock,
                                                        picked_up, fresh):
    picked_up.hears(GREETING)
    assert voicemail.tick(donna, now=clock.t) is False     # hanging up first
    assert picked_up.stopped == 1 and fresh == [1]
    assert esc.live("alex") == []                         # call not over yet
    picked_up.alive = False
    assert voicemail.tick(donna, now=clock.t) is True
    assert not notes.get_reminder("alex", "r1")["acked"]
    e, = esc.live("alex")
    assert e["rid"] == "r1" and e["last"] == "voicemail"
    assert e["next_at"] == clock.t + 240
    donna.calls.session = None
    run(donna, esc, clock, 250)
    assert len(esc.dialer.placed) == 2                     # she called again
    events = [m["text"] for m in donna.kb("alex").recent(20)
              if m["role"] == "event"]
    assert any("voicemail, not Alex" in t for t in events)
    assert voicemail.tick(donna, now=clock.t) is False     # once per call


def test_a_person_picking_up_is_left_alone(donna, esc, clock, picked_up,
                                           fresh):
    picked_up.hears("Hello? Yeah, I'm up.")
    for dt in (0, 20, 70):
        assert voicemail.tick(donna, now=clock.t + dt) is False
    picked_up.hears(GREETING, after=80)        # said much later: not a greeting
    assert voicemail.tick(donna, now=clock.t + 90) is False
    assert picked_up.stopped == 0 and fresh == []
    assert notes.get_reminder("alex", "r1")["acked"] and esc.live("alex") == []


def test_a_greeting_that_arrives_in_two_pieces_still_counts(donna, esc, clock,
                                                            picked_up):
    picked_up.hears("Alex Rivera", after=3)
    assert voicemail.tick(donna, now=clock.t) is False
    assert picked_up.stopped == 0                          # not judged yet
    picked_up.hears("is not available. At the tone", after=7)
    voicemail.tick(donna, now=clock.t + 2)
    assert picked_up.stopped == 1


def test_donnas_own_words_and_their_calls_to_her_dont_count(donna, esc, clock,
                                                            picked_up):
    picked_up.hears("Leave a message if I miss you.", who="Donna")
    assert voicemail.tick(donna, now=clock.t) is False
    assert picked_up.stopped == 0
    theirs = Session(clock.t, reason="")                   # they called her
    theirs.hears(GREETING)
    donna.calls.session = theirs
    assert voicemail.tick(donna, now=clock.t) is False
    assert theirs.stopped == 0


def test_a_wake_up_check_keeps_calling_too(donna, esc, clock):
    esc.dialer.outcomes = ["connected"]
    esc.start("alex", {"id": "wake-1", "text": "Haven't heard from you.",
                        "due": "today", "kind": "wake"})
    run(donna, esc, clock, 40)
    assert esc.live("alex") == []
    sess = Session(clock.t - 10, reason="a wake-up check")
    sess.hears(GREETING)
    sess.alive = False                         # it already hung up
    donna.calls.session = sess
    donna.kb("alex").add_message("user", "(call) " + GREETING, ts=clock.t - 4)
    assert voicemail.tick(donna, now=clock.t) is True
    e, = esc.live("alex")
    donna.calls.session = None
    run(donna, esc, clock, 250)                # the greeting isn't "they texted"
    assert len(esc.dialer.placed) == 2


def test_a_call_long_over_when_first_seen_is_old_news(donna, esc, clock,
                                                      picked_up, fresh):
    """This module loads by hot deploy: the last call (voicemail or not) is
    still daemon.calls.session, ended an hour ago. Don't start calling."""
    picked_up.hears(GREETING)
    picked_up.alive = False
    picked_up.started = clock.t - 3600
    assert voicemail.tick(donna, now=clock.t) is False
    assert voicemail.tick(donna, now=clock.t + 1) is False
    assert notes.get_reminder("alex", "r1")["acked"] and esc.live("alex") == []
    assert fresh == [] and picked_up.stopped == 0


def test_a_text_sent_while_the_voicemail_call_wraps_up_stops_the_calls(
        donna, esc, clock, picked_up):
    """He declines, it goes to voicemail, he texts "im up" a moment later:
    the escalation was "answered" then, so that text stopped nothing."""
    from donna import quiet
    picked_up.hears(GREETING)
    voicemail.tick(donna, now=clock.t)
    quiet.saw_them(donna.kb("alex"), now=clock.t + 20)
    picked_up.alive = False
    assert voicemail.tick(donna, now=clock.t + 60) is False
    assert notes.get_reminder("alex", "r1")["acked"] and esc.live("alex") == []
    assert voicemail.tick(donna, now=clock.t + 61) is False


def test_a_call_that_never_wraps_up_is_given_up_on(donna, esc, clock,
                                                   picked_up):
    picked_up.hears(GREETING)
    voicemail.tick(donna, now=clock.t)
    assert voicemail.tick(donna, now=clock.t + 300) is False   # still waiting
    assert voicemail._state["pending"] is picked_up
    assert voicemail.tick(donna, now=clock.t + 601) is False
    assert voicemail._state["pending"] is None and esc.live("alex") == []


def test_a_failed_save_is_tried_again(donna, esc, clock, picked_up,
                                      monkeypatch):
    picked_up.hears(GREETING)
    voicemail.tick(donna, now=clock.t)
    picked_up.alive = False
    save = esc._save

    def broken(pid, data):
        raise OSError("disk")
    monkeypatch.setattr(esc, "_save", broken)
    with pytest.raises(OSError):
        voicemail.tick(donna, now=clock.t + 1)
    monkeypatch.setattr(esc, "_save", save)
    assert voicemail.tick(donna, now=clock.t + 2) is True
    assert esc.live("alex")


def test_heard_first_reads_a_real_call_sessions_transcript(donna, esc, clock):
    from donna import calls
    s = calls.CallSession(donna, "alex", audio_factory=lambda: None,
                          reason="an important reminder: PA3")
    s._log("donna", "Hey Alex, it's Donna.", ts=s.started + 1)
    s._log("user", GREETING, ts=s.started + 7)
    s._log("user", "said much later", ts=s.started + 90)
    assert voicemail.heard_first(s) == GREETING
    assert voicemail.is_greeting(voicemail.heard_first(s))


def test_no_call_or_no_matching_escalation_is_a_no_op(donna, esc, clock):
    assert voicemail.tick(donna, now=clock.t) is False
    donna.calls.session = None
    assert voicemail.tick(donna, now=clock.t) is False
    stray = Session(clock.t - 10)
    stray.hears(GREETING)
    stray.alive = False
    donna.calls.session = stray
    assert voicemail.tick(donna, now=clock.t) is False
    assert esc.live("alex") == []


def test_call_pass_runs_the_voicemail_check(donna, esc, monkeypatch):
    seen = []
    monkeypatch.setattr(voicemail, "tick", lambda d, now=None: seen.append(d))
    donna.calls = types.SimpleNamespace(poll=lambda: None,
                                        active=lambda: False)
    donna._call_pass()
    assert seen == [donna]
