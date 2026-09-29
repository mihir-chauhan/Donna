"""Important reminders: the #important / #acked tags, ack texts, and the
call-until-acked loop through a fake dialer and a fake clock. Nothing real
is touched: no FaceTime, no AX, no audio, no Claude."""
import datetime as dt
import types

import pytest

from donna import _cap_notes as notes
from donna import capabilities, escalate, facetime, quiet
from donna.messages import FakeIO

from tests.test_donna import FakeLLM, fake_llm, root  # noqa: F401
from donna import daemon

T0 = dt.datetime(2026, 9, 29, 8, 45).timestamp()
REAL_IN_WINDOW = quiet.in_window        # conftest switches quiet hours off


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


class FakeDialer:
    """Each placed call rings for `ring` seconds, then takes the next
    scripted outcome ("missed" by default)."""
    dry = False

    def __init__(self, clock, outcomes=(), ring=20.0, ok=True):
        self.clock = clock
        self.outcomes = list(outcomes)
        self.ring = ring
        self.ok = ok
        self.placed = []
        self.hung_up = 0
        self.current = None

    def place(self, handle):
        self.placed.append((self.clock(), handle))
        self.current = self.outcomes.pop(0) if self.outcomes else "missed"
        return self.ok

    def state(self, placed_at, now):
        return self.current if now - placed_at >= self.ring else "ringing"

    def hang_up(self):
        self.hung_up += 1
        return True


class FakeCalls:
    def __init__(self):
        self.sessions = []
        self.released = []

    def active(self):
        return False

    def prepare(self, pid, greeting):
        return {"greeting": greeting}

    def release(self, prep):
        self.released.append(prep)

    def start_session(self, pid, prep, answered, reason="", placed_at=None):
        self.sessions.append((pid, prep["greeting"], reason, placed_at))


@pytest.fixture
def donna(root, fake_llm):  # noqa: F811
    d = daemon.Donna(io=FakeIO(), root=root, use_ajap=False,
                     capabilities=types.SimpleNamespace())
    d._caps = types.SimpleNamespace(due_reminders=capabilities.due_reminders)
    # The wake check these tests exercise (settings.wake_checks is empty by
    # default; this is the documented example rule).
    d.settings.wake_checks = [{
        "name": "comm200", "person": "alex", "days": ["mon", "wed", "fri"],
        "at": "12:30", "since": "09:00",
        "text": "Haven't heard from you since 9am and COMM 200 is at 1:30, "
                "an hour from now."}]
    for pid in ("me", "alex"):
        d.poll_person(pid)
    yield d
    d.shutdown()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def esc(donna, clock, monkeypatch):
    dialer = FakeDialer(clock)
    e = escalate.Escalator(donna, dialer=dialer, clock=clock)
    donna._escalator = e
    donna.calls = FakeCalls()
    monkeypatch.setattr(e, "_prepare", lambda pid, g: {"greeting": g})
    donna.settings.escalate_every_mins = 4
    donna.settings.escalate_max_calls = 3
    return e


def pa3(pid="alex"):
    return notes.add_reminder(pid, "CS 350 PA3 is due at 11:45am",
                              "2026-09-29 11:45", important=True,
                              lead="3 hours")


def run(donna, esc, clock, secs, step=2.0):
    end = clock.t + secs
    while clock.t < end:
        esc.tick()
        clock.t += step


# ------------------------------------------------------------ reminders file
def test_important_tag_round_trip_and_lead_time(root):  # noqa: F811
    r = pa3()
    assert r["due"] == dt.datetime(2026, 9, 29, 8, 45)       # 3 h before
    line = open(notes.reminders_path("alex")).read()
    assert "| due 2026-09-29 08:45 | #important CS 350 PA3" in line
    got = notes.get_reminder("alex", r["id"])
    assert got["important"] and not got["acked"]
    assert got["text"] == "CS 350 PA3 is due at 11:45am"   # no tag in text
    notes.ack_reminder("alex", "PA3")
    got = notes.get_reminder("alex", r["id"])
    assert got["acked"] and not got["done"]
    assert "#important #acked CS 350" in open(notes.reminders_path("alex")).read()
    assert "[IMPORTANT]" in notes.fmt_reminder(got) and "[acked]" in notes.fmt_reminder(got)
    notes.snooze_reminder("alex", r["id"], "2026-09-29 10:00")
    assert not notes.get_reminder("alex", r["id"])["acked"]  # due again later


def test_plain_reminders_unchanged(root):  # noqa: F811
    r = notes.add_reminder("alex", "Buy printer paper", "tomorrow 9am")
    assert not r["important"]
    assert "#" not in open(notes.reminders_path("alex")).read()
    with pytest.raises(ValueError):
        notes.add_reminder("alex", "x", None, lead="3 hours")    # no due
    assert notes.parse_lead("90 min") == dt.timedelta(minutes=90)
    assert notes.parse_lead("an hour") == dt.timedelta(hours=1)
    assert notes.parse_lead("soonish") is None


def test_tools(root):  # noqa: F811
    out = capabilities.h_add_reminder("alex", "Submit PA3", "2026-09-29 11:45",
                                      important=True, lead="3 hours")
    assert "[IMPORTANT]" in out and "FaceTime" in out and "08:45" not in out
    assert capabilities.h_ack_reminder("alex") == \
        "No important reminder is calling them right now."
    assert "Acked" in capabilities.h_ack_reminder("alex", "PA3")
    notes.add_reminder("alex", "Read chapter 4", "tomorrow 9am")
    assert "FaceTime" in capabilities.h_set_reminder_important("alex", "chapter 4")
    assert notes.find_reminder("alex", "chapter 4")["important"]
    for name in ("ack_reminder", "set_reminder_important"):
        assert name in capabilities.TOOLS


# ------------------------------------------------------------ ack texts
@pytest.mark.parametrize("text,verdict", [
    ("ack", "ack"), ("Ack.", "ack"), ("got it", "ack"), ("Got it!!", "ack"),
    ("ok", "ack"), ("👍", "ack"), ("ok ok stop calling", "ack"),
    ("im up", "ack"), ("I'm on it", "ack"), ("done", "done"),
    ("done, submitted it", "done"), ("already finished it lol", None),
    ("not done yet", None), ("no idea", None),
    ("what's the weather tomorrow", None),
    ("can you look into the claude code blog post about speed and summarize", None),
    ("stop calling me it's not due yet", "ack"), ("", None)])
def test_ack_verdict(text, verdict):
    assert escalate.ack_verdict(text) == verdict


# ------------------------------------------------------------ the loop
def test_due_important_reminder_texts_then_calls_until_cap(donna, esc, clock,
                                                           fake_llm):
    fake_llm.reply = "PA3 is due at 11:45. Calling you till you ack."
    pa3()
    assert donna.reminders_tick("alex", now=clock.t) == 1
    assert donna.io.texts("alex") == ["PA3 is due at 11:45. Calling you till you ack."]
    assert "IMPORTANT" in fake_llm.runs[-1]["prompt"]
    assert "every 4 min" in fake_llm.runs[-1]["prompt"]
    assert len(esc.live("alex")) == 1
    run(donna, esc, clock, 60)                     # call 1 rings, no answer
    assert len(esc.dialer.placed) == 1
    assert esc.dialer.placed[0][1] == "+15550000002"      # their phone
    run(donna, esc, clock, 120)                    # < 4 min later: quiet
    assert len(esc.dialer.placed) == 1
    run(donna, esc, clock, 600)                    # calls 2 and 3, then stop
    assert len(esc.dialer.placed) == 3
    assert esc.live("alex") == []
    assert donna.io.texts("alex")[-1].startswith(
        "Called you 3 times over 9 min about: CS 350 PA3")
    gaps = [b[0] - a[0] for a, b in zip(esc.dialer.placed, esc.dialer.placed[1:])]
    assert all(236 <= g <= 262 for g in gaps), gaps
    assert not notes.get_reminder("alex", "r1")["acked"]    # still open


def test_calls_past_8_until_the_3_hour_safety_stop(donna, esc, clock):
    donna.settings.escalate_max_calls = 0          # the default: no count cap
    donna.settings.escalate_max_hours = 3
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    run(donna, esc, clock, 2 * 3600, step=5.0)
    assert len(esc.dialer.placed) > 8               # didn't stop at 8
    assert len(esc.live("alex")) == 1
    before = len(donna.io.texts("alex"))
    run(donna, esc, clock, 3600, step=5.0)
    assert esc.live("alex") == []                  # 3 h: safety stop
    first = esc.dialer.placed[0][0]
    assert all(t - first < 3 * 3600 for t, _ in esc.dialer.placed)
    assert len(esc.dialer.placed) >= 40             # every ~4 min for 3 h
    msg = donna.io.texts("alex")[-1]
    assert len(donna.io.texts("alex")) == before + 1
    assert "42 times over 3 hours about: CS 350 PA3" in msg and "safety limit" in msg
    assert not notes.get_reminder("alex", "r1")["acked"]    # still open
    assert esc._load("alex")["r1"]["status"] == "gave_up"


def test_no_hour_cap_keeps_calling(donna, esc, clock):
    donna.settings.escalate_max_calls = 0
    donna.settings.escalate_max_hours = 0           # 0 = never stop
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    run(donna, esc, clock, 5 * 3600, step=10.0)
    assert len(esc.dialer.placed) > 60 and len(esc.live("alex")) == 1
    donna.io.say("alex", "ack")
    donna.poll_person("alex")
    assert esc.live("alex") == []
    n = len(esc.dialer.placed)
    run(donna, esc, clock, 900)
    assert len(esc.dialer.placed) == n


def test_pickup_speaks_the_reminder_and_acks(donna, esc, clock):
    esc.dialer.outcomes = ["missed", "connected"]
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    run(donna, esc, clock, 300)
    assert len(esc.dialer.placed) == 2
    (pid, greeting, reason, placed_at), = donna.calls.sessions
    assert pid == "alex" and "important reminder: CS 350 PA3 is due at 11:45am" in greeting
    assert "PA3" in reason and placed_at == esc.dialer.placed[1][0]
    assert notes.get_reminder("alex", "r1")["acked"]
    assert esc.live("alex") == [] and esc.dialer.hung_up == 0
    run(donna, esc, clock, 900)
    assert len(esc.dialer.placed) == 2             # no more calls
    events = [m["text"] for m in donna.kb("alex").recent(20) if m["role"] == "event"]
    assert any("picked up Donna's call" in t for t in events)


def test_short_pickup_counts_too(donna, esc, clock):
    esc.dialer.outcomes = ["answered_ended"]
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    run(donna, esc, clock, 60)
    assert notes.get_reminder("alex", "r1")["acked"] and esc.live("alex") == []
    assert donna.calls.sessions == []


def test_ack_text_stops_the_ringing_call(donna, esc, clock, fake_llm):
    esc.dialer.ring = 1000                         # still ringing
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    run(donna, esc, clock, 10)
    assert esc.ringing == ("alex", "r1")
    fake_llm.reply = "Got it, I'll stop calling."
    donna.io.say("alex", "ack")
    assert donna.poll_person("alex") == 1
    assert esc.dialer.hung_up == 1 and esc.ringing is None
    assert esc.live("alex") == []
    assert notes.get_reminder("alex", "r1")["acked"]
    assert "acknowledged the important reminder" in fake_llm.runs[-1]["prompt"] + \
        str(fake_llm.runs[-1].get("system", ""))
    assert donna.io.texts("alex")[-1] == "Got it, I'll stop calling."
    run(donna, esc, clock, 900)
    assert len(esc.dialer.placed) == 1


def test_done_text_marks_it_done(donna, esc, clock):
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    run(donna, esc, clock, 30)
    donna.io.say("alex", "done")
    donna.poll_person("alex")
    r = notes.get_reminder("alex", "r1")
    assert r["done"] and esc.live("alex") == []


def test_other_texts_dont_ack(donna, esc, clock):
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    donna.io.say("alex", "what's the weather tomorrow")
    donna.poll_person("alex")
    assert len(esc.live("alex")) == 1


def test_an_ok_with_nothing_calling_is_left_alone(donna, esc):
    assert donna.resolve_escalation_ack("alex", [{"text": "ok"}]) == ("", "")


def test_completing_or_snoozing_the_reminder_stops_calls(donna, esc, clock):
    esc.dialer.ring = 1000
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    run(donna, esc, clock, 10)
    assert esc.ringing
    capabilities.h_complete_reminder("alex", "PA3")
    run(donna, esc, clock, 4)
    assert esc.ringing is None and esc.dialer.hung_up == 1 and esc.live("alex") == []


def test_quiet_hours_hold_the_calls(donna, esc, clock, monkeypatch):
    """Due before quiet hours (8:45am here), surfaced once they've begun:
    held until they end."""
    state = {"on": True}
    monkeypatch.setattr(quiet, "in_window", lambda s, now=None:
                        state["on"] and now >= clock.t)
    pa3()
    clock.t += 60
    donna.reminders_tick("alex", now=clock.t)
    assert donna.io.sent == []                     # the text is held too
    run(donna, esc, clock, 600)
    assert esc.dialer.placed == []
    e, = esc.live("alex")
    assert e["next_at"] == escalate.quiet_end(donna.settings, clock.t)
    state["on"] = False
    clock.t = e["next_at"]
    run(donna, esc, clock, 10)
    assert len(esc.dialer.placed) == 1


@pytest.fixture
def real_quiet(monkeypatch):
    monkeypatch.setattr(quiet, "in_window", REAL_IN_WINDOW)


def test_a_wake_up_set_inside_quiet_hours_rings_at_its_time(donna, esc, clock,
                                                            real_quiet):
    """Oct 2: "WAKE UP" set for 6am, quiet hours run to 8am. He picked 6."""
    six = dt.datetime(2026, 10, 2, 6, 0)
    clock.t = six.timestamp() + 5
    assert quiet.in_window(donna.settings, clock.t)
    notes.add_reminder("alex", "WAKE UP. Swim at the rec center 6:45am",
                       "2026-10-02 06:00", important=True)
    donna.reminders_tick("alex", now=clock.t)
    run(donna, esc, clock, 10)
    assert len(esc.dialer.placed) == 1 and esc.ringing == ("alex", "r1")
    run(donna, esc, clock, 600)                    # no answer: keeps calling
    assert len(esc.dialer.placed) >= 2


def test_calls_started_in_the_evening_stop_at_quiet_hours(donna, esc, clock,
                                                          real_quiet):
    late = dt.datetime(2026, 10, 1, 23, 50)
    clock.t = late.timestamp() + 5
    donna.settings.escalate_max_calls = 0
    notes.add_reminder("alex", "Submit MATH 450 HW4", "2026-10-01 23:50",
                       important=True)
    donna.reminders_tick("alex", now=clock.t)
    run(donna, esc, clock, 30 * 60)
    last = max(t for t, _ in esc.dialer.placed)
    assert dt.datetime.fromtimestamp(last) < dt.datetime(2026, 10, 2, 0, 0)
    e, = esc.live("alex")
    assert e["last"] == "quiet hours"


def test_only_call_people_get_calls(donna, esc, clock, fake_llm):
    pa3("me")
    donna.reminders_tick("me", now=clock.t)
    assert esc.live("me") == [] and len(donna.io.texts("me")) == 1
    assert "IMPORTANT" not in fake_llm.runs[-1]["prompt"]
    run(donna, esc, clock, 60)
    assert esc.dialer.placed == []


def test_calls_that_wont_place_text_once(donna, esc, clock):
    esc.dialer.ok = False
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    n = len(donna.io.sent)
    run(donna, esc, clock, 3 * 240 + 30)
    wont = [t for t in donna.io.texts("alex")[n:] if "wouldn't go through" in t]
    assert len(wont) == 1


def test_state_survives_a_restart(donna, esc, clock):
    esc.dialer.ring = 1000
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    run(donna, esc, clock, 10)
    fresh = escalate.Escalator(donna, dialer=esc.dialer, clock=clock)
    esc.dialer.current, esc.dialer.ring = "missed", 0
    fresh.tick()
    e, = fresh.live("alex")
    assert e["attempts"] == 1 and e["placed_at"] == 0 and e["last"] == "no answer"


def test_dry_run_never_touches_facetime(donna, clock, monkeypatch, tmp_path):
    donna.settings.escalate_dry_run = True
    monkeypatch.setattr(facetime, "place_call",
                        lambda *a, **k: pytest.fail("real call placed"))
    e = escalate.Escalator(donna, clock=clock)
    donna._escalator = e
    assert isinstance(e.dialer, escalate.DryRunDialer)
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    e.tick()
    assert len(e.dialer.placed) == 1
    log = open(e.log_path).read()
    assert "[dry run]" in log and "would call" in log


def test_idle_reason_while_ringing(donna, esc, clock):
    esc.dialer.ring = 1000
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    esc.tick()
    assert "important-reminder call" in donna.idle_reason()


# ------------------------------------------------------------ facetime bits
def test_outgoing_state():
    s = facetime.outgoing_state
    assert s(0, 10, ["End", "0:05", "Alex Rivera"], False) == "connected"
    assert s(0, 10, ["End", "Calling…", "Alex Rivera"], False) == "ringing"
    assert s(0, 10, ["End", "Due 11:45 AM"], False) == "ringing"
    assert s(0, 80, ["End", "Alex Rivera"], False) == "connected"
    assert s(0, 10, [], False) == "none"
    assert s(0, 10, [], {"answered": False, "secs": 0}) == "missed"
    assert s(0, 10, [], {"answered": True, "secs": 3}) == "answered_ended"
    assert facetime.call_url("+1 (510) 555-0100") == "facetime-audio://+15105550100"
    assert facetime.call_url("a@b.com") == "facetime-audio://a@b.com"


# ------------------------------------------------------------ wake checks
from zoneinfo import ZoneInfo
_TZ = ZoneInfo("America/New_York")        # settings.quiet_tz


def at(*a):
    return dt.datetime(*a, tzinfo=_TZ).timestamp()


WED_1230 = at(2026, 9, 30, 12, 30)                    # a Wednesday


@pytest.fixture
def wake(donna, esc, clock):
    clock.t = WED_1230 - 60
    donna.settings.escalate_max_calls = 0
    return esc


def test_wake_check_calls_if_silent_since_9am(donna, wake, clock, fake_llm):
    donna.kb("alex").add_message("user", "night donna",
                                  ts=at(2026, 9, 30, 4, 10))
    run(donna, wake, clock, 50)
    assert wake.dialer.placed == [] and donna.io.sent == []   # not 12:30 yet
    run(donna, wake, clock, 60)
    assert len(wake.dialer.placed) == 1
    assert "COMM 200 is at 1:30" in donna.io.texts("alex")[-1]
    e, = wake.live("alex")
    assert e["kind"] == "wake"
    run(donna, wake, clock, 600)
    assert len(wake.dialer.placed) == 3            # re-calling
    # Any text at all stops it, and Donna still answers it normally.
    fake_llm.reply = "Morning. It's 62 and sunny."
    donna.io.say("alex", "whats the weather")
    donna.poll_person("alex")
    assert wake.live("alex") == []
    prompt = fake_llm.runs[-1]["prompt"]
    assert "wake-up check" in prompt and "Answer their message as usual" in prompt
    assert donna.io.texts("alex")[-1] == "Morning. It's 62 and sunny."
    run(donna, wake, clock, 900)
    assert len(wake.dialer.placed) == 3
    assert notes.list_reminders("alex") == []     # no reminders-file entry


def test_wake_check_skipped_if_he_texted_after_9(donna, wake, clock):
    donna.kb("alex").add_message("user", "on my way to class",
                                  ts=at(2026, 9, 30, 9, 5))
    run(donna, wake, clock, 300)
    assert wake.dialer.placed == [] and donna.io.sent == []
    assert "skipped, they texted at 9:05 AM" in open(wake.log_path).read()


def test_wake_check_only_on_its_days_and_once(donna, wake, clock):
    clock.t = at(2026, 9, 29, 12, 29)      # Tuesday
    run(donna, wake, clock, 600)
    assert wake.dialer.placed == []
    clock.t = WED_1230
    wake.tick()
    donna.kb("alex").add_message("user", "up", ts=clock.t + 10)
    clock.t += 20
    run(donna, wake, clock, 900)
    assert len(wake.dialer.placed) == 1            # fired once, stopped
    assert wake.live("alex") == []


def test_wake_check_keeps_calling_past_8_and_class_time(donna, wake, clock):
    donna.settings.escalate_max_calls = 0          # the defaults
    donna.settings.escalate_max_hours = 3
    run(donna, wake, clock, 90 * 60, step=5.0)
    assert len(wake.dialer.placed) > 8
    assert len(wake.live("alex")) == 1             # still at it past 1:30
    run(donna, wake, clock, 2 * 3600, step=5.0)
    assert wake.live("alex") == []                 # 3 h safety stop
    last = max(t for t, _ in wake.dialer.placed)
    assert last < at(2026, 9, 30, 15, 30)
    msg = donna.io.texts("alex")[-1]
    assert msg.startswith("Called you ") and "safety limit" in msg


def test_wake_check_stops_at_a_rules_cutoff(donna, wake, clock):
    donna.settings.escalate_max_calls = 0
    rule = dict(donna.settings.wake_checks[0], until="13:30")
    donna.settings.wake_checks = [rule]
    run(donna, wake, clock, 75 * 60)
    last = max(t for t, _ in wake.dialer.placed)
    assert last < at(2026, 9, 30, 13, 30)
    assert wake.live("alex") == []


def test_wake_pickup_says_why(donna, wake, clock):
    wake.dialer.outcomes = ["connected"]
    run(donna, wake, clock, 120)
    (pid, greeting, reason, _), = donna.calls.sessions
    assert "COMM 200 is at 1:30" in greeting and "making sure you're up" in greeting
    assert reason.startswith("a wake-up check")
    assert wake.live("alex") == []


def test_wake_check_ok_text_is_a_short_confirmation(donna, wake, clock, fake_llm):
    run(donna, wake, clock, 100)
    fake_llm.reply = "Good. No more calls."
    donna.io.say("alex", "im up")
    donna.poll_person("alex")
    assert wake.live("alex") == []
    assert donna.io.texts("alex")[-1] == "Good. No more calls."


# ------------------------------------------------------------ call-backs
def test_call_now_rings_at_once_even_in_quiet_hours(donna, esc, clock,
                                                    monkeypatch):
    monkeypatch.setattr(quiet, "in_window", lambda s, now: True)
    assert esc.call_now("alex", "they asked", greeting="Hey, you asked?") \
        == "calling"
    run(donna, esc, clock, 30)
    assert len(esc.dialer.placed) == 1
    assert esc.call_now("alex", "again") == "already calling"


def test_call_back_pickup_talks_with_its_greeting(donna, esc, clock):
    esc.dialer.outcomes = ["connected"]
    esc.call_now("alex", "they asked", greeting="Hey Alex, what's up?")
    run(donna, esc, clock, 30)
    assert donna.calls.sessions[0][1] == "Hey Alex, what's up?"
    assert "call-back" in donna.calls.sessions[0][2]
    assert esc.live("alex") == []


def test_call_back_gives_up_quietly_after_its_window(donna, esc, clock):
    donna.settings.escalate_max_calls = 0
    esc.call_now("alex", "missed their call")
    run(donna, esc, clock, escalate.CALLBACK_SECS + 300)
    assert len(esc.dialer.placed) == 3            # at 0, 4 and 8 min
    assert esc.live("alex") == []
    assert not [t for t in donna.io.texts("alex") if "safety" in t]


def test_any_text_stops_a_call_back(donna, esc, clock, fake_llm):
    esc.dialer.ring = 1000
    esc.call_now("alex", "missed their call")
    run(donna, esc, clock, 10)
    clock.t += 5
    fake_llm.reply = "Here. What's the recap?"
    donna.io.say("alex", "nvm, texting it: Taylor wants a deck")
    donna.poll_person("alex")
    assert esc.live("alex") == [] and esc.dialer.hung_up == 1
    assert "FaceTiming them back" in fake_llm.runs[-1]["prompt"] + \
        str(fake_llm.runs[-1].get("system", ""))


def test_a_call_back_that_wont_place_texts_why_at_once(donna, esc, clock):
    esc.dialer.ok = False
    esc.dialer.blocker = lambda: "my Mac's lid is closed, so it's half asleep"
    esc.call_now("alex", "they asked")
    run(donna, esc, clock, 5)
    wont = [t for t in donna.io.texts("alex") if "wouldn't go through" in t]
    assert len(wont) == 1 and "lid is closed" in wont[0]


def test_reminder_failure_text_says_why(donna, esc, clock):
    esc.dialer.ok = False
    esc.dialer.blocker = lambda: "my Mac's lid is closed, so it's half asleep"
    pa3()
    donna.reminders_tick("alex", now=clock.t)
    run(donna, esc, clock, 3 * 240 + 30)
    wont = [t for t in donna.io.texts("alex") if "wouldn't go through" in t]
    assert len(wont) == 1 and "lid is closed" in wont[0]


def test_call_me_tool(donna, esc, clock):
    import asyncio
    from donna import tools
    ts = {t.name: t for t in tools.build(donna, "alex")}
    out = asyncio.run(ts["call_me"].handler({"why": "Taylor recap"}))
    assert "calling" in str(out) and not out.get("is_error")
    run(donna, esc, clock, 5)
    assert len(esc.dialer.placed) == 1
    ts = {t.name: t for t in tools.build(donna, "me")}
    out = asyncio.run(ts["call_me"].handler({}))
    assert out.get("is_error")
