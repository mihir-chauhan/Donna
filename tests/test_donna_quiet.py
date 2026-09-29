"""Quiet hours (midnight-8am, Chicago) and the 8am morning summary.

Nothing real is touched (FakeIO, fake Claude, temp data). conftest turns
quiet hours off for every other test; here `quiet_now` turns them on.
"""
import datetime
import os
import types
from zoneinfo import ZoneInfo

import pytest

from ajap import imessage
from donna import daemon, persons, quiet, settings as settingsmod
from donna.messages import FakeIO

from tests.test_donna import FakeLLM, fake_llm, root  # noqa: F401  (fixtures)

REAL_IN_WINDOW = quiet.in_window        # imported before conftest patches it
TZ = ZoneInfo("America/New_York")


def at(hour, minute=0, day=29):
    return datetime.datetime(2026, 9, day, hour, minute, tzinfo=TZ).timestamp()


@pytest.fixture
def donna(root, fake_llm):  # noqa: F811
    d = daemon.Donna(io=FakeIO(), root=root, use_ajap=False,
                     capabilities=types.SimpleNamespace())
    d._background = lambda fn, *a: fn(*a)       # synchronous in tests
    for pid in persons.IDS:
        d.poll_person(pid)
    yield d
    d.shutdown()


@pytest.fixture
def quiet_now(monkeypatch):
    """Quiet hours on; flip `state["on"]` to end them."""
    state = {"on": True}
    monkeypatch.setattr(quiet, "in_window",
                        lambda settings, now=None: state["on"])
    return state


# ------------------------------------------------------------ the window

@pytest.mark.parametrize("hour,minute,inside", [
    (0, 0, True), (3, 30, True), (7, 59, True), (8, 0, False),
    (12, 0, False), (23, 59, False)])
def test_window_is_midnight_to_8am_local_tz(hour, minute, inside):
    s = settingsmod.Settings()
    assert REAL_IN_WINDOW(s, at(hour, minute)) is inside


def test_window_off_switch():
    s = settingsmod.Settings(quiet_hours=False)
    assert REAL_IN_WINDOW(s, at(3)) is False


def test_window_uses_local_tz_not_utc():
    s = settingsmod.Settings()
    # 06:00 UTC is 2am in New York (EDT): quiet.
    utc6 = datetime.datetime(2026, 9, 29, 6, tzinfo=datetime.timezone.utc)
    assert REAL_IN_WINDOW(s, utc6.timestamp()) is True


# ------------------------------------------------------------ holding

def test_nothing_is_texted_overnight_it_is_queued(donna, fake_llm, quiet_now,
                                                  tmp_path):
    donna._caps = types.SimpleNamespace(due_reminders=lambda pid, now: [
        {"id": "r1", "text": "Pay tuition"}] if pid == "alex" else [])
    donna.reminders_tick("alex")
    donna.task_notify("alex", "Research done: 3 labs found. PDF attached.")
    f = tmp_path / "report.pdf"
    f.write_bytes(b"%PDF-1.4")
    ok, detail = donna.send_file("alex", str(f))
    assert ok and "held" in detail
    assert donna.send("alex", "psst") is True
    assert donna.io.sent == [] and donna.io.files == []
    assert fake_llm.runs == []              # nothing even composed
    q = quiet.queued(donna.kb("alex"))
    assert [i["kind"] for i in q] == ["event", "event", "file", "text"]
    assert "Pay tuition" in q[0]["text"]
    assert quiet.queued(donna.kb("me")) == []      # never mixed


def test_they_text_first_so_donna_answers(donna, fake_llm, quiet_now):
    fake_llm.reply = "Still up? It's due Friday."
    donna.io.say("alex", "when is the MATH 450 hw due")
    assert donna.poll_person("alex") == 1
    assert donna.io.texts("alex") == ["Still up? It's due Friday."]
    # A quick follow-up (e.g. a task they just asked for) still goes out.
    fake_llm.reply = "Done — found it."
    donna.task_notify("alex", "found it")
    assert donna.io.texts("alex")[-1] == "Done — found it."
    # Sam didn't text: she stays quiet.
    donna.task_notify("me", "her task finished")
    assert donna.io.texts("me") == []
    assert len(quiet.queued(donna.kb("me"))) == 1


def test_awake_window_runs_out(donna, quiet_now):
    k = donna.kb("alex")
    quiet.saw_them(k, now=1000.0)
    s = donna.settings
    assert quiet.holding(k, s, now=1000.0 + 60) is False
    assert quiet.holding(k, s, now=1000.0 + s.quiet_awake_secs + 1) is True


# ------------------------------------------------------------ AJAP's texts

def test_ajap_texts_are_held_per_person(donna, quiet_now):
    imessage.set_hold_hook(quiet.ajap_hook(donna))
    cfg = types.SimpleNamespace(person_id="alex")
    ok, detail = imessage.send_text(cfg, 'AJAP — Orbital Works: reply "A7 approve"')
    assert ok and "held" in detail
    [item] = quiet.queued(donna.kb("alex"))
    assert item["source"] == "ajap" and "A7 approve" in item["text"]
    assert quiet.queued(donna.kb("me")) == []
    # Donna's own sends skip the hook (she already decided).
    with imessage.unheld():
        assert imessage._held(cfg, text="x") is False
    quiet_now["on"] = False
    assert imessage._held(cfg, text="x") is False


# ------------------------------------------------------------ 8am summary

def test_morning_summary_at_8_per_person(donna, fake_llm, quiet_now,
                                         tmp_path):
    k = donna.kb("alex")
    donna.task_notify("alex", "LinkedIn drafts ready")
    f = tmp_path / "drafts.pdf"
    f.write_bytes(b"%PDF-1.4")
    donna.send_file("alex", str(f))
    quiet.hold(k, "text", text='AJAP — Sonor: reply "A3 approve"',
               source="ajap")
    donna.task_notify("me", "Sam's secret thing")

    assert donna.daily_brief_tick("alex", now=at(7, 59)) is False
    quiet_now["on"] = False
    fake_llm.reply = "Morning! 2 emails matter, CS 340 lab due today."
    assert donna.daily_brief_tick("alex", now=at(8, 0)) is True
    [run] = fake_llm.runs
    assert "MORNING SUMMARY" in run["prompt"]
    assert "LinkedIn drafts ready" in run["prompt"]
    assert "email_list" in run["prompt"] and "calendar_events" in run["prompt"]
    assert "secret thing" not in run["prompt"]          # Sam's stays hers
    texts = donna.io.texts("alex")
    assert texts[0] == "Morning! 2 emails matter, CS 340 lab due today."
    assert texts[-1] == 'AJAP — Sonor: reply "A3 approve"'   # verbatim, after
    assert [p for _, p in donna.io.files] == [os.path.abspath(str(f))]
    assert quiet.queued(k) == []
    assert quiet.queued(donna.kb("me"))                  # untouched
    # Once a day.
    assert donna.daily_brief_tick("alex", now=at(8, 1)) is False
    assert donna.daily_brief_tick("alex", now=at(9, 0)) is False
    # Sam gets her own.
    assert donna.daily_brief_tick("me", now=at(8, 1)) is True
    assert "secret thing" in fake_llm.runs[-1]["prompt"]
    assert "LinkedIn" not in fake_llm.runs[-1]["prompt"]


def test_brief_sent_late_if_donna_was_down_but_not_after_noon(donna,
                                                               fake_llm):
    assert donna.daily_brief_tick("alex", now=at(10, 30)) is True
    assert donna.daily_brief_tick("me", now=at(12, 5)) is False   # too late
    assert len(fake_llm.runs) == 1


def test_after_noon_held_items_still_go_out(donna, fake_llm, quiet_now):
    donna.task_notify("me", "Flights compared")
    quiet_now["on"] = False
    fake_llm.reply = "While you slept: flights compared, PDF's in your texts."
    assert donna.daily_brief_tick("me", now=at(13, 0)) is True
    assert "Flights compared" in fake_llm.runs[0]["prompt"]
    assert "MORNING SUMMARY" not in fake_llm.runs[0]["prompt"]
    assert quiet.queued(donna.kb("me")) == []


def test_summary_falls_back_to_plain_text(donna, fake_llm, quiet_now):
    donna.task_notify("alex", "Study guide for CS 370 done")
    quiet_now["on"] = False
    fake_llm.error = "boom"
    donna.daily_brief_tick("alex", now=at(8, 0))
    [text] = donna.io.texts("alex")
    assert "Good morning" in text and "CS 370" in text


def test_morning_gathers_tasks_for_that_person_only(donna, quiet_now):
    rows = [
        {"id": "t1", "person_id": "alex", "title": "LinkedIn drafts",
         "state": "done", "updated": at(3), "result": "5 drafts in a PDF",
         "artifacts": ["/x/drafts.pdf"], "last_update": "", "error": ""},
        {"id": "t2", "person_id": "alex", "title": "BD intern watch",
         "state": "running", "updated": at(4), "last_update": "checking"},
        {"id": "t3", "person_id": "alex", "title": "Email Rob",
         "state": "waiting_input", "updated": at(5),
         "pending_question": "Which address?"},
        {"id": "t4", "person_id": "alex", "title": "Old thing",
         "state": "done", "updated": at(3, day=20), "result": "old"},
    ]
    store = types.SimpleNamespace(for_person=lambda pid: [
        r for r in rows if r["person_id"] == pid])
    donna.tasks = types.SimpleNamespace(store=store)
    from donna import morning
    facts = morning.gather(donna, "alex", since=at(0), held=[])
    lines = "\n".join(facts["Background tasks"])
    assert "finished: LinkedIn drafts" in lines and "drafts.pdf" in lines
    assert "still working: BD intern watch" in lines
    assert "waiting on them: Email Rob" in lines and "Which address?" in lines
    assert "Old thing" not in lines
    assert morning.gather(donna, "me", since=at(0),
                          held=[])["Background tasks"] == []


def test_ajap_questions_wait_for_the_morning(donna, quiet_now):
    assert donna.brief_waiting("alex", now=at(8, 0)) is True
    donna.kb("alex").set("brief_day", "2026-09-29")
    assert donna.brief_waiting("alex", now=at(8, 0)) is False
