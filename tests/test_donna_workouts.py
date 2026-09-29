"""Workout calls: sessions on the training calendar -> text + FaceTime until
they pick up or text, with a per-day call style. Fake calendar, fake dialer,
fake clock: no Graph, no FaceTime, no Claude."""
import datetime as dt
import json
import os

import pytest

from donna import _cap_notes as notes
from donna import escalate as escalate_mod
from donna import workouts

from tests.test_donna import FakeLLM, fake_llm, root  # noqa: F401
from tests.test_donna_escalate import (Clock, FakeCalls, FakeDialer, at,  # noqa: F401
                                       clock, donna, esc, run)

NOTES = ("Distance: 3 mi\nEstimated duration: 40 min\n"
         "Goal: Build aerobic base and durability (bones, tendons) at low stress.\n")


def ev(title, start, mins=70, eid=None, notes_=NOTES, all_day=False):
    return {"id": eid or f"id-{title}-{start}", "title": title, "start": start,
            "end": start + mins * 60, "all_day": all_day, "notes": notes_}


class FakeCal:
    def __init__(self, events):
        self.events = events
        self.calls = 0

    def __call__(self, pid, calendar, start, end):
        self.calls += 1
        assert calendar == "Training Plan"
        return [e for e in self.events if start.timestamp() <= e["start"] < end.timestamp()]


@pytest.fixture
def wk(donna, esc, clock):
    donna.settings.workout_calls = True
    donna.settings.escalate_max_calls = 8
    cal = FakeCal([
        ev("Weights: Day A - back & biceps", at(2026, 10, 1, 6, 45)),     # Thu morning
        ev("Run: 2.5 mi easy", at(2026, 10, 1, 18, 15)),                   # Thu evening
        ev("Optional: 20 min easy spin", at(2026, 10, 1, 16, 0)),
        ev("RACE DAY", at(2026, 10, 1, 0, 0), all_day=True),
    ])
    esc._workouts = workouts.WorkoutCalls(donna, esc, clock=clock, fetch=cal, background=False)
    esc.cal = cal
    return esc


def test_off_by_default(donna, esc, clock):
    assert donna.settings.workout_calls is False
    clock.t = at(2026, 10, 1, 6, 20)
    run(donna, esc, clock, 600)
    assert esc.dialer.placed == []


def test_morning_wake_up_call_rings_in_quiet_hours(donna, wk, clock, monkeypatch):
    from donna import quiet
    monkeypatch.setattr(quiet, "in_window", lambda settings, now=None: True)
    clock.t = at(2026, 10, 1, 6, 10)          # quiet hours (before 8am)
    run(donna, wk, clock, 60)
    assert wk.dialer.placed == []             # not yet: 30 min lead
    run(donna, wk, clock, 5 * 60)             # 6:15 -> first call
    assert len(wk.dialer.placed) == 1
    e, = wk.live("alex")
    assert e["kind"] == "workout" and e["quiet_ok"]
    assert donna.io.sent == []                # the text would be stale in the morning summary
    run(donna, wk, clock, 10 * 60)
    assert len(wk.dialer.placed) >= 3         # re-calling every 4 min
    assert notes.list_reminders("alex") == []    # nothing in the reminders file


def test_evening_session_waits_out_quiet_hours_like_other_calls(donna, wk, clock, monkeypatch):
    from donna import quiet
    monkeypatch.setattr(quiet, "in_window", lambda settings, now=None: True)
    monkeypatch.setattr(escalate_mod, "quiet_end", lambda s, now: now + 10 ** 6)
    clock.t = at(2026, 10, 1, 17, 44)
    run(donna, wk, clock, 300)
    assert wk.dialer.placed == []             # not a wake-up call: held


def test_calls_stop_after_session_start(donna, wk, clock):
    clock.t = at(2026, 10, 1, 6, 14)
    run(donna, wk, clock, 60 * 60)
    last = max(t for t, _ in wk.dialer.placed)
    assert last < at(2026, 10, 1, 7, 0)       # until = start + 15 min
    assert wk.live("alex") == []


def test_any_text_stops_workout_calls(donna, wk, clock, fake_llm):
    clock.t = at(2026, 10, 1, 17, 44)
    run(donna, wk, clock, 120)
    assert len(wk.dialer.placed) == 1
    assert "Run: 2.5 mi easy at 6:15 PM" in donna.io.texts("alex")[-1]
    fake_llm.reply = "Good. Go get it."
    donna.io.say("alex", "yeah heading out")
    donna.poll_person("alex")
    assert wk.live("alex") == []
    assert "before a workout" in fake_llm.runs[-1]["prompt"]
    run(donna, wk, clock, 900)
    assert len(wk.dialer.placed) == 1


def test_optional_and_all_day_skipped_and_fires_once(donna, wk, clock):
    clock.t = at(2026, 10, 1, 15, 25)
    run(donna, wk, clock, 45 * 60)            # optional 4pm session window
    assert wk.dialer.placed == []
    clock.t = at(2026, 10, 1, 17, 46)
    wk.tick()
    donna.kb("alex").add_message("user", "ok", ts=clock.t + 5)
    clock.t += 10
    run(donna, wk, clock, 30 * 60)
    assert len(wk.dialer.placed) == 1         # fired once, not again after the ack


def test_no_session_no_call(donna, wk, clock):
    wk.cal.events = []                        # exam day: nothing on the calendar
    clock.t = at(2026, 10, 6, 6, 0)
    run(donna, wk, clock, 14 * 3600, step=30)
    assert wk.dialer.placed == []


def test_styles_alternate_and_are_logged(donna, wk, clock):
    s = donna.settings
    assert workouts.style_for(s, dt.date(2026, 9, 30)) == "drill"
    assert workouts.style_for(s, dt.date(2026, 10, 1)) == "calm"
    assert workouts.style_for(s, dt.date(2026, 10, 2)) == "drill"
    s.workout_style_by_day = {"2026-10-01": "drill"}
    assert workouts.style_for(s, dt.date(2026, 10, 1)) == "drill"
    s.workout_style_by_day = {}
    s.workout_call_style = "calm"
    assert workouts.style_for(s, dt.date(2026, 10, 2)) == "calm"
    s.workout_call_style = "alternate"
    wk.dialer.outcomes = ["connected"]
    clock.t = at(2026, 10, 1, 6, 15)
    run(donna, wk, clock, 120)
    (pid, greeting, reason, _), = donna.calls.sessions
    assert "Hey Alex, it's Donna" in greeting and "weights, Day A" in greeting
    assert "build aerobic base" in greeting and "40 min" in greeting
    assert "CALM" in reason
    log = donna.kb("alex").get(workouts.STYLE_KEY)
    assert log["2026-10-01"]["style"] == "calm"
    assert "calm: Weights: Day A" in open(os.path.join(donna.root, "logs", "workout-calls.log")).read()


def test_spoken_titles():
    st = workouts.spoken_title
    assert st("Run: 3 mi easy") == "run, 3 miles easy"
    assert st("Swim: 1 mi endurance") == "swim, 1 mile endurance"
    assert st("Weights A: back + biceps + shoulders, abs (light)") == \
        "Weights A, back and biceps, plus shoulders and abs, a light session"
    assert st("Brick: 30 mi bike + 1 mi run") == "brick, 30 miles bike and 1 mile run"


def test_drill_greeting_is_tough_not_insulting():
    s = type("S", (), {"quiet_tz": "America/New_York", "workout_race_date": "2027-07-18",
                       "workout_race_name": "Spring Half Marathon"})()
    e = ev("Swim: 0.6 mi technique", at(2026, 9, 30, 17, 0))
    g, text, ctx = workouts.messages(e, "drill", "Alex", s, at(2026, 9, 30, 16, 30))
    assert "Sergeant Donna" in g and "swim, 0.6 miles technique" in g and "5 PM" in g
    assert "291 days" in g
    for bad in ("slob", "lazy", "pathetic", "fat", "loser", "worthless"):
        assert bad not in (g + text).lower()
    assert "never insulting" in ctx
    g2, _, _ = workouts.messages(e, "calm", "Alex", s, at(2026, 9, 30, 16, 30))
    assert g2.startswith("Hey Alex, it's Donna") and "Sergeant" not in g2


def test_calendar_fetched_rarely(donna, wk, clock):
    clock.t = at(2026, 10, 1, 12, 0)
    run(donna, wk, clock, 30 * 60)
    assert wk.cal.calls <= 4                  # ~every 10 min, not every tick


def test_tool_sets_style_and_persists(donna, wk):
    import asyncio
    from donna import tools
    ts = {t.name: t for t in tools.build(donna, "alex")}
    out = asyncio.run(ts["workout_calls"].handler({"style": "drill"}))
    text = out["content"][0]["text"]
    assert "Style mode: drill" in text and "Workout calls: ON" in text
    assert json.load(open(os.path.join(donna.root, "config.json")))["workout_call_style"] == "drill"
    out = asyncio.run(ts["workout_calls"].handler({"enabled": False}))
    assert "Workout calls: OFF" in out["content"][0]["text"]
    assert donna.settings.workout_calls is False


def test_no_race_set_means_no_countdown():
    s = type("S", (), {"quiet_tz": "America/New_York"})()
    e = ev("Run: 3 mi easy", at(2026, 9, 30, 17, 0))
    g, text, _ = workouts.messages(e, "drill", "Alex", s, at(2026, 9, 30, 16, 30))
    assert "days to" not in g and "days to" not in text
