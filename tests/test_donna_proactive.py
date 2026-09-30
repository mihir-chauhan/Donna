"""The proactive control loop (donna/proactive.py): task checks and the
actions they trigger, the urgency gate, state that stops repeats, the daemon
side (requests, the prepared 8am briefing). Temp data only; no Claude, no
Outlook, no Messages."""
import json
import os
import sqlite3
import time
import types

import pytest

from donna import proactive
from tests.test_donna_quiet import at, donna, quiet_now  # noqa: F401
from tests.test_donna import FakeLLM, fake_llm, root  # noqa: F401


def make_tasks(root, rows):
    os.makedirs(os.path.join(root, "task_logs"), exist_ok=True)
    c = sqlite3.connect(os.path.join(root, "tasks.db"))
    c.execute("create table tasks (id text, person_id text, kind text, "
              "title text, brief text, state text, updated real, folder text, "
              "worktrees text, last_update text, result text, error text, "
              "pending_question text, size text)")
    for r in rows:
        r = {"kind": "general", "brief": "b", "folder": "", "worktrees": "[]",
             "last_update": "", "result": "", "error": "",
             "pending_question": None, "size": "small", **r}
        c.execute("insert into tasks values (:id,:person_id,:kind,:title,"
                  ":brief,:state,:updated,:folder,:worktrees,:last_update,"
                  ":result,:error,:pending_question,:size)", r)
    c.commit()
    c.close()


def requests(root):
    d = os.path.join(root, "proactive", "requests")
    return [json.load(open(os.path.join(d, f))) for f in sorted(os.listdir(d))
            if f.endswith(".json")]


@pytest.fixture
def texts(monkeypatch):
    sent = []
    from donna import capabilities
    monkeypatch.setattr(capabilities, "call", lambda pid, name, args=None:
                        sent.append((name, args)) or "ok")
    return sent


def test_stalled_task_nudged_then_restarted_once(root, monkeypatch):  # noqa: F811
    now = time.time()
    make_tasks(root, [{"id": "s1", "person_id": "alex", "title": "Study guide",
                       "state": "running", "updated": now - 60 * 60}])
    monkeypatch.setattr(proactive, "_daemon_up", lambda: True)
    st, facts = proactive.load_state(), {}
    proactive.check_tasks(st, facts, now)
    [r] = requests(root)
    assert r["action"] == "reply" and r["task_id"] == "s1"
    assert facts["tasks"]["stalled"][0]["id"] == "s1"
    assert os.path.exists(os.path.join(root, "proactive", "handled", "s1"))
    # Same quiet spell: no second nudge.
    proactive.check_tasks(st, facts, now + 60)
    assert len(requests(root)) == 1
    # Still quiet long after the nudge: cancel + one follow-up task.
    later = now + 2 * 3600
    proactive.check_tasks(st, facts, later)
    acts = [r["action"] for r in requests(root)]
    assert acts == ["reply", "cancel", "start_task"]
    assert "Study guide" in requests(root)[-1]["brief"]
    proactive.check_tasks(st, facts, later + 3600)
    assert len(requests(root)) == 3


def test_failed_task_gets_one_followup_unless_redone(root, monkeypatch):  # noqa: F811
    now = time.time()
    make_tasks(root, [
        {"id": "f1", "person_id": "alex", "title": "Fix iMessage image handling",
         "state": "failed", "updated": now - 3600, "error": "buffer size"},
        {"id": "d1", "person_id": "alex", "title": "Fix iMessage images + homework",
         "state": "done", "updated": now - 1800},
        {"id": "f2", "person_id": "alex", "title": "Brightspace grades export",
         "state": "failed", "updated": now - 3600, "error": "timeout"},
        {"id": "x1", "person_id": "me", "title": "Sam's thing",
         "state": "failed", "updated": now - 3600},
    ])
    st, facts = proactive.load_state(), {}
    proactive.check_tasks(st, facts, now)
    [r] = requests(root)
    assert r["action"] == "start_task" and "Brightspace grades" in r["brief"]
    assert "timeout" in r["context"]
    proactive.check_tasks(st, facts, now + 600)
    assert len(requests(root)) == 1          # remembered in state


def test_failed_followup_escalates(root, texts, monkeypatch):  # noqa: F811
    now = time.time()
    make_tasks(root, [{"id": "f3", "person_id": "alex",
                       "title": "Fix failed task: Brightspace export",
                       "state": "failed", "updated": now - 60,
                       "error": "login broke"}])
    st = proactive.load_state()
    st["briefed_day"] = proactive.today()          # briefing already out
    monkeypatch.setattr(proactive, "local_now", lambda n=None:
                        __import__("datetime").datetime(2026, 9, 30, 14, 0))
    proactive.check_tasks(st, {}, now)
    assert requests(root) == []
    # Not a text: a "needs you" item in the 2-hourly status.
    from donna import supervise
    assert texts == []
    [item] = supervise.read_since(0)
    assert item["kind"] == "needs" and "Couldn't fix" in item["text"]


def test_urgent_gate_holds_for_briefing_caps_and_dedupes(root, texts,  # noqa: F811
                                                         monkeypatch):
    import datetime as dt
    from donna import supervise
    monkeypatch.setattr(supervise, "mode", lambda s=None: "live")   # the old gate, task_updates=live
    clock = {"t": dt.datetime(2026, 9, 30, 6, 30)}
    monkeypatch.setattr(proactive, "local_now", lambda n=None: clock["t"])
    st = proactive.load_state()
    proactive.urgent(st, "a", "Due within 24h: CS 340 lab")
    assert texts == []                        # before the 8am briefing: held
    clock["t"] = dt.datetime(2026, 9, 30, 13, 0)
    st["briefed_day"] = "2026-09-30"
    proactive.urgent(st, "a", "same thing again")
    assert texts == []                        # already said
    for i in range(6):
        proactive.urgent(st, f"k{i}", f"thing {i}")
    assert len(texts) == proactive.MAX_URGENT_PER_DAY - 1   # "a" counts
    clock["t"] = dt.datetime(2026, 9, 30, 23, 30)
    proactive.urgent(st, "soft", "an email", soft=True)
    assert len(texts) == proactive.MAX_URGENT_PER_DAY - 1   # quiet: held
    kinds = [e["kind"] for e in proactive.journal_since(0)]
    assert kinds.count("urgent") == 1 + 6 + 1


def test_state_survives_and_journal_reads_back(root):  # noqa: F811
    st = proactive.load_state()
    st["reported"]["x"] = time.time()
    st["reported"]["old"] = time.time() - 30 * 86400
    proactive.save_state(st)
    st2 = proactive.load_state()
    assert "x" in st2["reported"] and "old" not in st2["reported"]
    proactive.journal("action", "did a thing")
    assert proactive.journal_since(time.time() - 5)[0]["text"] == "did a thing"
    log = open(os.path.join(root, "proactive", "proactive.log")).read()
    assert "[action] did a thing" in log


def test_consume_requests_runs_task_actions(root):  # noqa: F811
    calls = []
    tm = types.SimpleNamespace(
        start_task=lambda pid, kind, brief, context="", size="small",
        origin="person": calls.append(("start", pid, brief, origin)) or "t9",
        reply=lambda pid, tid, text: calls.append(("reply", tid)) or True,
        cancel=lambda pid, tid: calls.append(("cancel", tid)) or True)
    proactive.request("reply", task_id="a1", text="status?")
    proactive.request("start_task", kind="general", brief="Continue: X")
    assert proactive.consume_requests(types.SimpleNamespace(tasks=tm)) == 2
    assert calls == [("reply", "a1"), ("start", "alex", "Continue: X", "self")]
    assert requests(root) == []
    done = open(os.path.join(root, "proactive", "requests", "done.jsonl"))
    assert len(done.read().splitlines()) == 2


def test_clean_sms_strips_markdown_and_emoji():
    t = proactive.clean_sms("## NEEDS YOU\n**CS 340** lab 🔥\n* reply to Morgan")
    assert t == "NEEDS YOU\nCS 340 lab \n- reply to Morgan"


def test_training_reads_plan(tmp_path, monkeypatch):
    import datetime as dt
    plan = [{"title": "Swim: 0.5 mi technique", "start": "2026-09-30T18:00",
             "end": "2026-09-30T19:10", "pool": "Rec Center", "milestone": None},
            {"title": "Run", "start": "2026-10-05T18:00",
             "end": "2026-10-05T19:00"}]
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(plan))
    monkeypatch.setattr(proactive, "TRAINING_PLAN", str(p))
    out = proactive.training(dt.date(2026, 9, 30))
    assert out == ["2026-09-30 18:00-19:10 Swim: 0.5 mi technique @ Rec Center"]


def test_morning_sends_prepared_briefing(donna, quiet_now, root):  # noqa: F811
    import datetime as dt
    day = dt.datetime.fromtimestamp(at(8, 0)).strftime("%Y-%m-%d")
    pdf = os.path.join(root, "brief.pdf")
    open(pdf, "wb").write(b"%PDF-1.4")
    meta = {"day": day, "text": "Morning. 3 fixes overnight.", "pdf": pdf,
            "built_at": at(7, 40), "dry": False}
    d = os.path.join(root, "proactive", "briefings")
    os.makedirs(d, exist_ok=True)
    json.dump(meta, open(os.path.join(d, day + ".json"), "w"))
    quiet_now["on"] = False
    import donna.proactive as pmod
    orig = pmod.today
    pmod.today = lambda now=None: day
    try:
        assert donna.daily_brief_tick("alex", now=at(8, 0)) is True
    finally:
        pmod.today = orig
    texts = donna.io.texts("alex")
    assert texts[0] == "Morning. 3 fixes overnight."
    assert [p for _, p in donna.io.files] == [pdf]
    saved = json.load(open(os.path.join(d, day + ".json")))
    assert saved["sent_at"]
    assert proactive.load_state()["briefed_day"] == day


def test_morning_falls_back_without_prepared_briefing(donna, fake_llm,  # noqa: F811
                                                      quiet_now):
    quiet_now["on"] = False
    fake_llm.reply = "Morning! Old-style summary."
    assert donna.daily_brief_tick("alex", now=at(8, 0)) is True
    assert donna.io.texts("alex")[0] == "Morning! Old-style summary."


def test_brief_drops_fixed_problems_and_keeps_calendar_first():
    e = {"kind": "problem", "text": "calendar check failed: timeout"}
    assert proactive._resolved(e, {"calendar": {"text": "Wed: 1pm x"}})
    assert not proactive._resolved(e, {"calendar": {"error": "down"}})
    facts = {"at": 1, "tasks": {"finished": [
        {"id": "a", "since_last_brief": True}, {"id": "b"},
        {"id": "c", "unreported": True}]}, "calendar": {"text": "x"}}
    f = proactive._facts_for_prompt(facts)
    assert list(f)[0] == "calendar"
    assert [x["id"] for x in f["tasks"]["finished"]] == ["a", "c"]


def test_anticipation_schedule(monkeypatch):
    import datetime as dt
    clock = {"t": dt.datetime(2026, 9, 30, 7, 10)}
    monkeypatch.setattr(proactive, "local_now", lambda n=None: clock["t"])
    now = time.time()
    st = {"last_anticipate": now - 600}
    assert proactive.anticipate_due(st, {}, now) == "pre-briefing"
    st["prebrief_day"] = "2026-09-30"
    assert proactive.anticipate_due(st, {}, now) == ""
    mail = {"email": {"important": [{"needs_reply": True,
                                     "seen_at": now - 60}]}}
    st["last_anticipate"] = now - 3600
    assert proactive.anticipate_due(st, mail, now) == "new important email"
    st["last_anticipate"] = now - 5 * 3600
    assert proactive.anticipate_due(st, {}, now) == "scheduled"


def test_lock_serializes_runs(root):  # noqa: F811
    a = proactive._lock("tick")
    assert a is not None and proactive._lock("tick") is None
    assert proactive._locked("tick")
    a.close()
    assert not proactive._locked("tick")


def test_brightspace_silent_break_starts_one_fix_task(root, monkeypatch):  # noqa: F811
    from donna import capabilities
    monkeypatch.setattr(capabilities, "call", lambda pid, name, args=None:
                        "No active courses.")
    st = proactive.load_state()
    proactive._brightspace_health(st, time.time())
    proactive._brightspace_health(st, time.time())
    [r] = requests(root)
    assert r["action"] == "start_task" and "Brightspace" in r["brief"]
    assert st["bs_baseline"] is False
    monkeypatch.setattr(capabilities, "call", lambda pid, name, args=None:
                        "- CS 340: Operating Systems")
    proactive._brightspace_health(proactive.load_state(), time.time())
    assert len(requests(root)) == 1


def test_calendar_check_reads_all_calendars_and_names_missed_ones(root, monkeypatch):  # noqa: F811
    import datetime as dt
    from donna import capabilities as caps
    now = time.time()
    day = dt.datetime.combine(proactive.local_now(now).date(), dt.time())
    ev = lambda title, cal, h1, m1, h2, m2: {
        "title": title, "calendar": cal, "all_day": False, "location": "",
        "start": day.replace(hour=h1, minute=m1), "end": day.replace(hour=h2, minute=m2)}

    def events(pid, start, end, info=None):
        info.update(read=["Calendar", "Spring 2025"], missed=["Training Plan"])
        return [ev("CS 370", "Spring 2025", 9, 30, 10, 20), ev("Grant training", "Calendar", 10, 0, 11, 0)]

    monkeypatch.setattr(caps, "_events", events)
    st, facts = proactive.load_state(), {}
    proactive.check_calendar(st, facts, now)
    cal = facts["calendar"]
    assert "CS 370 [Spring 2025]" in cal["text"] and "Grant training [Calendar]" in cal["text"]
    assert "NOT READ" in cal["text"] and "Training Plan" in cal["text"]
    assert len(cal["conflicts"]) == 1 and "CS 370" in cal["conflicts"][0]     # across calendars


def test_apply_sweep_hands_one_batch_a_day_to_a_task(root, monkeypatch):  # noqa: F811
    from donna import insights
    monkeypatch.setattr(proactive, "_budget_level", lambda: "normal")
    for i in range(10):
        insights.queue_apply("ability", f"idea {i}", url=f"https://i/reel/C{i}/")
    st, facts, now = proactive.load_state(), {}, time.time()
    proactive.check_apply(st, facts, now)
    [r] = requests(root)
    assert r["action"] == "start_task" and r["size"] == "large"
    assert "C0/" in r["brief"] and "C7/" in r["brief"] and "C8/" not in r["brief"]
    rows = insights.read_apply()
    assert [x["status"] for x in rows].count("sent") == insights.APPLY_BATCH
    assert all(x["request"] == r["id"] for x in rows if x["status"] == "sent")
    proactive.check_apply(st, facts, now + 3600)          # once a day
    assert len(requests(root)) == 1 and facts["apply_queue"] == 2
    proactive.check_apply(st, facts, now + proactive.APPLY_EVERY + 1)
    assert len(requests(root)) == 2


def test_apply_sweep_waits_for_budget_and_requeues_a_dropped_batch(root, monkeypatch):  # noqa: F811
    from donna import insights
    level = ["reserve"]
    monkeypatch.setattr(proactive, "_budget_level", lambda: level[0])
    insights.queue_apply("claude_tech", "playbook", url="https://i/reel/P/")
    st, now = proactive.load_state(), time.time()
    proactive.check_apply(st, {}, now)
    assert requests(root) == []
    level[0] = "normal"
    proactive.check_apply(st, {}, now)
    [r] = requests(root)
    # the daemon held it past HELD_REQUEST_MAX_AGE and dropped it
    d = os.path.join(root, "proactive", "requests")
    os.remove(os.path.join(d, r["id"] + ".json"))
    with open(os.path.join(d, "done.jsonl"), "a") as f:
        f.write(json.dumps({**r, "result": "dropped: held for the Claude "
                            "budget too long"}) + "\n")
    facts = {}
    monkeypatch.setattr(proactive, "request", lambda *a, **k: "R2")
    proactive.check_apply(st, facts, now + 60)
    # back in the queue and resent at once (that batch never ran)
    [row] = insights.read_apply()
    assert row["status"] == "sent" and row["request"] == "R2"


def test_apply_sweep_marks_a_batch_started_once_its_task_ran(root, monkeypatch):  # noqa: F811
    from donna import insights
    monkeypatch.setattr(proactive, "_budget_level", lambda: "normal")
    insights.queue_apply("ability", "tree memory", url="https://i/reel/T/")
    assert not insights.queue_apply("ability", "   ", url="")   # blank: no row
    st, now = proactive.load_state(), time.time()
    proactive.check_apply(st, {}, now)
    [r] = requests(root)
    d = os.path.join(root, "proactive", "requests")
    os.remove(os.path.join(d, r["id"] + ".json"))
    with open(os.path.join(d, "done.jsonl"), "a") as f:
        f.write(json.dumps({**r, "result": "Started task abcd1234."}) + "\n")
    proactive.check_apply(st, {}, now + 60)
    [row] = insights.read_apply()
    assert row["status"] == "started" and "abcd1234" in row["result"]
    assert requests(root) == []
